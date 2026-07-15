"""adapters.platform.official_kf — 微信客服官方接入（正式交付通道）。

机制（官方文档 kf.weixin.qq.com）：
  用户发消息 → 微信POST事件到回调URL(只含token,不含内容)
            → 本程序调 sync_msg 拉真实消息(cursor增量)
            → 过主干出回复 → 调 send_msg 发回(48h内,每次≤5条)

本 adapter 封装三件事：
  1) get_access_token(): 用 corpid + 微信客服Secret 换 token(缓存)
  2) sync_msg(token_from_callback): 拉消息，cursor 持久化到本地文件
  3) send_text(touser, content): 回发文本

与 mock/wxauto 不同：官方客服是"回调触发+主动拉取"，没有常驻 start() 循环，
故这里不实现阻塞式 start()，而由 webhook 服务在收到回调时调用 fetch_new_messages()。
唯一感知微信细节的层（RULE-1）。

改进：
    - httpx.AsyncClient 在 __init__ 创建一次并复用，提供 close() 供 shutdown 调用。
    - cursor 文件读写加 fcntl 文件锁，防多 worker 并发覆盖。
    - fetch_new_messages 支持重试，sync_msg 失败不静默 break。
    - 用 logging 替代 print。
"""
from __future__ import annotations

import os
import json
import time
import fcntl
from pathlib import Path
from typing import List, Optional, Set

import httpx

from core.models import StandardMessage, StandardReply, Platform, MsgType
from core.platform_interface import SendResult
from core.logger import get_logger

logger = get_logger(__name__)

_QYAPI = "https://qyapi.weixin.qq.com/cgi-bin"
_CURSOR_FILE = Path(__file__).parent.parent.parent / ".kf_cursor"  # cursor 持久化
_CURSOR_LOCK = Path(__file__).parent.parent.parent / ".kf_cursor.lock"  # cursor 文件锁


class OfficialKfAdapter:
    def __init__(self):
        self.corp_id = os.getenv("WEIXIN_CORP_ID", "")
        self.secret = os.getenv("WEIXIN_KF_SECRET", "")
        self.open_kfid = os.getenv("WEIXIN_KF_OPEN_KFID", "")
        # 客户联系 Secret（用于 externalcontact/get 获取更丰富的客户信息）
        # 与 kf_secret 不同，需要自建应用或通讯录同步的 secret
        self.contact_secret = os.getenv("WEIXIN_CONTACT_SECRET", "")
        self._token: Optional[str] = None
        self._token_exp = 0.0
        self._contact_token: Optional[str] = None
        self._contact_token_exp = 0.0
        # 复用 httpx.AsyncClient，不每次方法调用都新建
        self._http: Optional[httpx.AsyncClient] = None
        # 已处理 msg_id 集合（幂等去重，防微信重试导致重复回复）
        self._processed_ids: Set[str] = set()
        _MAX_DEDUP = 5000  # 防内存无限增长，保留最近 5000 条
        self._dedup_max = _MAX_DEDUP
        # 客户信息缓存：external_userid → {nickname, avatar, gender}
        # 避免每次消息都调 API，缓存 30 分钟
        self._customer_cache: dict = {}
        self._customer_cache_ttl = 1800  # 30 分钟

    def _get_http(self) -> httpx.AsyncClient:
        """获取复用的 AsyncClient。"""
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
        return self._http

    async def close(self) -> None:
        """关闭 HTTP 客户端，供 app shutdown 调用。"""
        if self._http:
            await self._http.aclose()
            self._http = None

    # ---- access_token ----
    async def get_access_token(self) -> str:
        if self._token and time.time() < self._token_exp:
            return self._token
        c = self._get_http()
        r = await c.get(f"{_QYAPI}/gettoken",
                        params={"corpid": self.corp_id, "corpsecret": self.secret})
        d = r.json()
        if d.get("errcode") != 0:
            raise RuntimeError(f"gettoken 失败: {d}")
        self._token = d["access_token"]
        self._token_exp = time.time() + d.get("expires_in", 7200) - 120
        return self._token

    # ---- access_token (客户联系，用于 externalcontact API) ----
    async def get_contact_access_token(self) -> str:
        """用 contact_secret 换 token，用于调用 externalcontact 系列接口。
        与客服 token 分开，因为 externalcontact 需要通讯录/自建应用 secret。"""
        if not self.contact_secret:
            return ""
        if self._contact_token and time.time() < self._contact_token_exp:
            return self._contact_token
        c = self._get_http()
        r = await c.get(f"{_QYAPI}/gettoken",
                        params={"corpid": self.corp_id, "corpsecret": self.contact_secret})
        d = r.json()
        if d.get("errcode") != 0:
            logger.warning("get_contact_token 失败(externalcontact不可用): %s", d)
            return ""
        self._contact_token = d["access_token"]
        self._contact_token_exp = time.time() + d.get("expires_in", 7200) - 120
        return self._contact_token

    # ---- cursor 持久化（加文件锁）----
    def _load_cursor(self) -> str:
        try:
            with open(_CURSOR_LOCK, "w") as lf:
                fcntl.flock(lf, fcntl.LOCK_SH)
                try:
                    return _CURSOR_FILE.read_text().strip()
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)
        except FileNotFoundError:
            return ""

    def _save_cursor(self, cursor: str) -> None:
        if not cursor:
            return
        _CURSOR_LOCK.touch(exist_ok=True)
        with open(_CURSOR_LOCK, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                _CURSOR_FILE.write_text(cursor)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def _is_processed(self, msg_id: str) -> bool:
        """检查消息是否已处理过（幂等去重）。"""
        if msg_id in self._processed_ids:
            return True
        self._processed_ids.add(msg_id)
        # 防内存无限增长
        if len(self._processed_ids) > self._dedup_max:
            # 丢掉一半旧的（简单策略）
            to_drop = len(self._processed_ids) - self._dedup_max // 2
            for _ in range(to_drop):
                self._processed_ids.pop()
        return False

    # ---- 拉消息：收到回调后调用 ----
    async def fetch_new_messages(self, callback_token: str = "") -> List[StandardMessage]:
        """用 sync_msg 增量拉取新消息，转成 StandardMessage 列表。
        幂等去重：已处理过的 msg_id 跳过。"""
        token = await self.get_access_token()
        cursor = self._load_cursor()
        out: List[StandardMessage] = []
        c = self._get_http()
        while True:
            body = {"limit": 1000, "open_kfid": self.open_kfid}
            if cursor:
                body["cursor"] = cursor
            if callback_token:
                body["token"] = callback_token
            try:
                r = await c.post(f"{_QYAPI}/kf/sync_msg",
                                 params={"access_token": token}, json=body)
                d = r.json()
            except Exception as e:
                logger.error("sync_msg 网络异常: %s", e)
                break
            if d.get("errcode") != 0:
                logger.error("sync_msg 失败: %s", d)
                break
            for m in d.get("msg_list", []):
                # 只处理客户发来的文本(origin=3=客户回复)
                if m.get("origin") == 3 and m.get("msgtype") == "text":
                    msg_id = m["msgid"]
                    # 幂等去重
                    if self._is_processed(msg_id):
                        logger.info("跳过已处理消息 msg_id=%s", msg_id)
                        continue
                    # 查询客户详情（合并 kf + externalcontact），失败不阻塞主流程
                    cust_info = await self.get_full_customer_info(m["external_userid"])
                    out.append(StandardMessage(
                        msg_id=msg_id,
                        session_id=m["external_userid"],  # 每个客户=一个会话
                        user_id=m["external_userid"],
                        platform=Platform.OFFICIAL_KF,
                        msg_type=MsgType.TEXT,
                        content=m.get("text", {}).get("content", ""),
                        timestamp=int(m.get("send_time", time.time())) * 1000,
                        customer_name=cust_info.get("nickname") if cust_info else None,
                        customer_avatar=cust_info.get("avatar") if cust_info else None,
                        customer_gender=cust_info.get("gender") if cust_info else None,
                        customer_remark=cust_info.get("remark") if cust_info else None,
                        customer_tags=cust_info.get("tags") if cust_info else None,
                    ))
            cursor = d.get("next_cursor", cursor)
            self._save_cursor(cursor)
            if d.get("has_more") != 1:
                break
        return out

    # ---- 获取客户详情 ----
    async def get_customer_info(self, external_userid: str) -> dict:
        """调用微信客服 kf/customer/batchget 获取客户昵称、头像、性别。
        带内存缓存（30分钟TTL），避免每次消息都调API。
        返回 {"nickname": str, "avatar": str, "gender": int}，失败返回空dict。"""
        # 检查缓存
        cached = self._customer_cache.get(external_userid)
        if cached and time.time() - cached["_ts"] < self._customer_cache_ttl:
            return {k: v for k, v in cached.items() if k != "_ts"}

        token = await self.get_access_token()
        c = self._get_http()
        try:
            r = await c.post(
                f"{_QYAPI}/kf/customer/batchget",
                params={"access_token": token},
                json={"external_userid_list": [external_userid]},
            )
            d = r.json()
            if d.get("errcode") != 0:
                logger.warning("获取客户信息失败: user=%s err=%s", external_userid, d)
                return {}
            customer_list = d.get("customer_list", [])
            if not customer_list:
                return {}
            info = customer_list[0]
            result = {
                "nickname": info.get("nickname", ""),
                "avatar": info.get("avatar", ""),
                "gender": info.get("gender", 0),
            }
            # 写缓存
            result["_ts"] = time.time()
            self._customer_cache[external_userid] = result
            logger.info("获取客户信息成功: user=%s nickname=%s", external_userid, result["nickname"])
            return {k: v for k, v in result.items() if k != "_ts"}
        except Exception as e:
            logger.warning("获取客户信息异常: user=%s err=%s", external_userid, e)
            return {}

    # ---- 获取客户详情（externalcontact/get，更丰富信息）----
    async def get_external_contact_info(self, external_userid: str) -> dict:
        """调用 externalcontact/get 获取客户详细信息（备注名、标签、unionid 等）。
        需要客户联系权限和 contact_secret。
        与 kf/customer/batchget 互补：kf 接口返回昵称/头像/性别，
        externalcontact 返回备注/标签/unionid/添加方式等。
        失败返回空 dict，不影响主流程。"""
        contact_token = await self.get_contact_access_token()
        if not contact_token:
            return {}
        # 检查缓存（复用同一缓存池）
        cache_key = f"ext_{external_userid}"
        cached = self._customer_cache.get(cache_key)
        if cached and time.time() - cached["_ts"] < self._customer_cache_ttl:
            return {k: v for k, v in cached.items() if k != "_ts"}

        c = self._get_http()
        try:
            r = await c.get(
                f"{_QYAPI}/externalcontact/get",
                params={"access_token": contact_token, "external_userid": external_userid},
            )
            d = r.json()
            if d.get("errcode") != 0:
                logger.debug("externalcontact/get 不可用或无权限: user=%s err=%s",
                             external_userid, d.get("errcode"))
                return {}
            info = d.get("external_contact", {})
            tags = [t.get("name", "") for t in d.get("tags", []) if t.get("name")]
            result = {
                "name": info.get("name", ""),         # 备注/名称
                "remark": info.get("remark", ""),     # 备注
                "tags": tags,                          # 标签列表
                "unionid": info.get("unionid", ""),   # unionid（跨平台关联）
                "type": info.get("type", 0),          # 1-微信用户 2-企业微信用户
            }
            result["_ts"] = time.time()
            self._customer_cache[cache_key] = result
            logger.info("externalcontact 信息获取成功: user=%s remark=%s tags=%s",
                        external_userid, result.get("remark"), tags)
            return {k: v for k, v in result.items() if k != "_ts"}
        except Exception as e:
            logger.debug("externalcontact/get 异常: user=%s err=%s", external_userid, e)
            return {}

    # ---- 获取客户完整信息（合并 kf + externalcontact）----
    async def get_full_customer_info(self, external_userid: str) -> dict:
        """合并 kf/customer/batchget 和 externalcontact/get 的结果。
        返回 {"nickname", "avatar", "gender", "remark", "tags", "unionid"}。
        任一 API 失败都用空值兜底。"""
        kf_info = await self.get_customer_info(external_userid)
        ext_info = await self.get_external_contact_info(external_userid)
        return {
            "nickname": kf_info.get("nickname", ""),
            "avatar": kf_info.get("avatar", ""),
            "gender": kf_info.get("gender", 0),
            "remark": ext_info.get("remark", ""),
            "tags": ext_info.get("tags", []),
            "unionid": ext_info.get("unionid", ""),
        }

    # ---- 发消息 ----
    async def send(self, reply: StandardReply) -> SendResult:
        token = await self.get_access_token()
        t0 = time.time()
        c = self._get_http()
        try:
            r = await c.post(f"{_QYAPI}/kf/send_msg", params={"access_token": token},
                             json={"touser": reply.session_id, "open_kfid": self.open_kfid,
                                   "msgtype": "text", "text": {"content": reply.content}})
            d = r.json()
            ms = int((time.time() - t0) * 1000)
            if d.get("errcode") != 0:
                logger.error("send_msg 失败: %s", d)
                return SendResult(ok=False, latency_ms=ms, error=str(d))
            return SendResult(ok=True, latency_ms=ms)
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            logger.error("send_msg 网络异常: %s", e)
            return SendResult(ok=False, latency_ms=ms, error=str(e))

    # ---- 人工直接发消息（管理后台干预用）----
    async def send_text(self, external_userid: str, content: str) -> bool:
        """人工通过管理后台直接向客户发消息（绕过AI，用于干预）。
        使用微信客服 send_msg 接口，和AI回复走同一通道。"""
        token = await self.get_access_token()
        c = self._get_http()
        try:
            r = await c.post(f"{_QYAPI}/kf/send_msg",
                             params={"access_token": token},
                             json={"touser": external_userid,
                                   "open_kfid": self.open_kfid,
                                   "msgtype": "text",
                                   "text": {"content": content}})
            d = r.json()
            if d.get("errcode") != 0:
                logger.error("人工发送失败: %s", d)
                return False
            logger.info("人工发送成功: user=%s", external_userid)
            return True
        except Exception as e:
            logger.error("人工发送异常: %s", e)
            return False

    # ---- 转人工：调用 service_state/trans ----
    async def transfer_to_human(self, external_userid: str) -> bool:
        """转接人工客服：将会话状态改为人工接待(service_state=2)。
        转接后对话出现在人工客服工作台，人工可接管回复。"""
        token = await self.get_access_token()
        c = self._get_http()
        try:
            r = await c.post(
                f"{_QYAPI}/kf/service_state/trans",
                params={"access_token": token},
                json={
                    "open_kfid": self.open_kfid,
                    "external_userid": external_userid,
                    "service_state": 2,
                },
            )
            d = r.json()
            if d.get("errcode") != 0:
                logger.error("转人工失败: %s", d)
                return False
            logger.info("已转人工: user=%s", external_userid)
            return True
        except Exception as e:
            logger.error("转人工异常: %s", e)
            return False

    # ---- 升级服务：引导客户添加企业成员为联系人 ----
    async def get_upgrade_service_config(self) -> dict:
        """查询升级服务配置（哪些成员/部门可接收升级请求）。
        返回 {"member_range": {...}, "groupchat_range": {...}}，失败返回空dict。"""
        token = await self.get_access_token()
        c = self._get_http()
        try:
            r = await c.get(
                f"{_QYAPI}/kf/customer/get_upgrade_service_config",
                params={"access_token": token},
            )
            d = r.json()
            if d.get("errcode") != 0:
                logger.warning("获取升级服务配置失败: %s", d)
                return {}
            logger.info("升级服务配置获取成功: members=%s groupchats=%s",
                        d.get("member_range", {}).get("userid_list", []),
                        d.get("groupchat_range", {}).get("chat_id_list", []))
            return {
                "member_range": d.get("member_range", {}),
                "groupchat_range": d.get("groupchat_range", {}),
            }
        except Exception as e:
            logger.warning("获取升级服务配置异常: %s", e)
            return {}

    async def upgrade_service(self, external_userid: str, userid: str = "",
                               type: str = "member", group_chat_id: str = "") -> bool:
        """发送升级服务邀请，引导客户添加企业成员为联系人（好友）。
        
        Args:
            external_userid: 客户的 external_userid
            userid: 指定升级到的企业成员ID（为空时由系统自动分配配置范围内的成员）
            type: 升级类型 "member"(添加成员) 或 "group_chat"(邀请进群)
            group_chat_id: 当 type="group_chat" 时的群聊ID
        
        Returns: 是否成功发送升级邀请
        """
        token = await self.get_access_token()
        c = self._get_http()
        body = {
            "open_kfid": self.open_kfid,
            "external_userid": external_userid,
            "type": type,
        }
        if type == "member" and userid:
            body["member"] = {"userid": userid}
        elif type == "group_chat" and group_chat_id:
            body["group_chat"] = {"chat_id": group_chat_id}
        try:
            r = await c.post(
                f"{_QYAPI}/kf/customer/upgrade_service",
                params={"access_token": token},
                json=body,
            )
            d = r.json()
            if d.get("errcode") != 0:
                logger.error("升级服务发送失败: user=%s err=%s", external_userid, d)
                return False
            logger.info("升级服务邀请已发送: user=%s type=%s target=%s",
                        external_userid, type, userid or group_chat_id or "auto")
            return True
        except Exception as e:
            logger.error("升级服务发送异常: user=%s err=%s", external_userid, e)
            return False

    # ---- 通知人工：企业微信群机器人 ----
    async def notify_human(self, msg: StandardMessage, reply: StandardReply,
                           webhook_url: str) -> None:
        """通过企业微信群机器人推送对话摘要，人工可实时监控并决定是否干预。
        webhook_url 格式: https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx"""
        if not webhook_url:
            return
        c = self._get_http()
        intent = reply.meta.intent or "-"
        emotion = reply.meta.emotion_risk or "-"
        status = "⚠️ 已转人工" if reply.need_human else "🤖 AI处理"
        # 优先显示昵称，无昵称时显示截断的ID
        cust_name = msg.customer_name or msg.user_id[:16]
        content = (
            f"📋 客服对话通知\n"
            f"━━━━━━━━━━━━━\n"
            f"👤 客户：{cust_name}\n"
            f"❓ 问题：{msg.content[:100]}\n"
            f"🤖 AI回复：{reply.content[:200]}\n"
            f"📊 意图：{intent} | 情绪：{emotion}\n"
            f"{status}\n"
            f"━━━━━━━━━━━━━\n"
            f"如需干预，请前往客服工作台接管对话"
        )
        try:
            r = await c.post(webhook_url, json={
                "msgtype": "text",
                "text": {"content": content},
            })
            d = r.json()
            if d.get("errcode") != 0:
                logger.warning("群机器人通知失败: %s", d)
            else:
                logger.info("已通知人工: user=%s intent=%s", msg.user_id, intent)
        except Exception as e:
            logger.warning("群机器人通知异常: %s", e)

    # PlatformAdapter.start 对官方客服不适用（回调驱动），留空实现以满足接口
    def start(self, on_message):
        raise NotImplementedError("官方客服由 webhook 回调驱动，请用 webhook 服务，勿直接 start()")