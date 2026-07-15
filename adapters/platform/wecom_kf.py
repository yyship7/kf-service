"""adapters.platform.wecom_kf — 企业微信客服 API 适配器（多场景统一入口）。

企业微信客服 API（kf.weixin.qq.com）：
  文档: https://kf.weixin.qq.com/api/doc/
  
一个企业微信客服账号可同时接入：
  - 微信小店商品页/订单页
  - 视频号主页
  - 小程序
  - 公众号
  - 外部网页（H5）
  - 二维码

机制（与 official_kf 相同的回调+拉取模式）：
  用户发消息 → 企业微信 POST 事件到回调 URL（只含 token，不含消息内容）
            → 本程序调 sync_msg 拉真实消息（cursor 增量）
            → 过主干 agent 出回复 → 调 send_msg 回发

与 official_kf.py 的区别：
  official_kf.py 和本文件 wecom_kf.py 都对接同一个企业微信客服 API。
  区别在于 official_kf 是当前已运行的公众号客服适配器（Platform.OFFICIAL_KF），
  而 wecom_kf 是新增的"多场景统一入口"适配器（Platform.WECOM_KF），
  用于区分不同来源的消息和统计，两者可以并行运行。

如果你只有一个企业微信客服账号，用 official_kf 即可。
如果你需要区分"公众号客服"和"小店/视频号客服"两个来源，可以同时运行两个适配器。

环境变量：
  WECOM_KF_CORP_ID       — 企业ID
  WECOM_KF_SECRET        — 微信客服 Secret
  WECOM_KF_OPEN_KFID     — 客服账号 open_kfid
  WECOM_KF_CALLBACK_TOKEN    — 回调 Token
  WECOM_KF_CALLBACK_AESKEY   — 回调 EncodingAESKey
"""
from __future__ import annotations

import os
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
_CURSOR_FILE = Path(__file__).parent.parent.parent / ".wecom_kf_cursor"
_CURSOR_LOCK = Path(__file__).parent.parent.parent / ".wecom_kf_cursor.lock"


class WeComKfAdapter:
    """企业微信客服 API 适配器（多场景统一入口）。
    
    实现 CallbackPlatformAdapter 契约：
      - fetch_new_messages(callback_token): 回调触发后用 sync_msg 增量拉取
      - send(reply): 通过 send_msg API 回复用户
    
    回调加解密复用 WeComCrypto（与 official_kf 相同算法）。
    """

    def __init__(self):
        self.corp_id = os.getenv("WECOM_KF_CORP_ID", "") or os.getenv("WEIXIN_CORP_ID", "")
        self.secret = os.getenv("WECOM_KF_SECRET", "")
        self.open_kfid = os.getenv("WECOM_KF_OPEN_KFID", "")
        self._token: Optional[str] = None
        self._token_exp = 0.0
        self._http: Optional[httpx.AsyncClient] = None
        self._processed_ids: Set[str] = set()
        self._dedup_max = 5000
        self._customer_cache: dict = {}
        self._customer_cache_ttl = 1800

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
        return self._http

    async def close(self) -> None:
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
            raise RuntimeError(f"wecom_kf gettoken 失败: {d}")
        self._token = d["access_token"]
        self._token_exp = time.time() + d.get("expires_in", 7200) - 120
        return self._token

    # ---- cursor 持久化（文件锁）----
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

    # ---- 幂等去重 ----
    def _is_processed(self, msg_id: str) -> bool:
        if msg_id in self._processed_ids:
            return True
        self._processed_ids.add(msg_id)
        if len(self._processed_ids) > self._dedup_max:
            to_drop = len(self._processed_ids) - self._dedup_max // 2
            for _ in range(to_drop):
                self._processed_ids.pop()
        return False

    # ---- 拉消息：收到回调后调用 ----
    async def fetch_new_messages(self, callback_token: str = "") -> List[StandardMessage]:
        """用 sync_msg 增量拉取新消息，转成 StandardMessage 列表。"""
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
                logger.error("wecom_kf sync_msg 网络异常: %s", e)
                break
            if d.get("errcode") != 0:
                logger.error("wecom_kf sync_msg 失败: %s", d)
                break
            for m in d.get("msg_list", []):
                if m.get("origin") == 3 and m.get("msgtype") == "text":
                    msg_id = m["msgid"]
                    if self._is_processed(msg_id):
                        continue
                    cust_info = await self.get_customer_info(m["external_userid"])
                    out.append(StandardMessage(
                        msg_id=msg_id,
                        session_id=m["external_userid"],
                        user_id=m["external_userid"],
                        platform=Platform.WECOM_SHOP_KF,  # 企业微信客服多场景统一标识
                        msg_type=MsgType.TEXT,
                        content=m.get("text", {}).get("content", ""),
                        timestamp=int(m.get("send_time", time.time())) * 1000,
                        customer_name=cust_info.get("nickname") if cust_info else None,
                        customer_avatar=cust_info.get("avatar") if cust_info else None,
                    ))
            cursor = d.get("next_cursor", cursor)
            self._save_cursor(cursor)
            if d.get("has_more") != 1:
                break
        return out

    # ---- 获取客户信息 ----
    async def get_customer_info(self, external_userid: str) -> dict:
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
                return {}
            customer_list = d.get("customer_list", [])
            if not customer_list:
                return {}
            info = customer_list[0]
            result = {
                "nickname": info.get("nickname", ""),
                "avatar": info.get("avatar", ""),
                "gender": info.get("gender", 0),
                "_ts": time.time(),
            }
            self._customer_cache[external_userid] = result
            return {k: v for k, v in result.items() if k != "_ts"}
        except Exception as e:
            logger.warning("wecom_kf 获取客户信息异常: user=%s err=%s", external_userid, e)
            return {}

    # ---- 发送消息 ----
    async def send(self, reply: StandardReply) -> SendResult:
        token = await self.get_access_token()
        t0 = time.time()
        c = self._get_http()
        try:
            r = await c.post(
                f"{_QYAPI}/kf/send_msg",
                params={"access_token": token},
                json={
                    "touser": reply.session_id,
                    "open_kfid": self.open_kfid,
                    "msgtype": "text",
                    "text": {"content": reply.content},
                },
            )
            d = r.json()
            ms = int((time.time() - t0) * 1000)
            if d.get("errcode") != 0:
                logger.error("wecom_kf send_msg 失败: %s", d)
                return SendResult(ok=False, latency_ms=ms, error=str(d))
            return SendResult(ok=True, latency_ms=ms)
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            logger.error("wecom_kf send_msg 网络异常: %s", e)
            return SendResult(ok=False, latency_ms=ms, error=str(e))

    # ---- 人工直接发消息 ----
    async def send_text(self, external_userid: str, content: str) -> bool:
        token = await self.get_access_token()
        c = self._get_http()
        try:
            r = await c.post(
                f"{_QYAPI}/kf/send_msg",
                params={"access_token": token},
                json={
                    "touser": external_userid,
                    "open_kfid": self.open_kfid,
                    "msgtype": "text",
                    "text": {"content": content},
                },
            )
            d = r.json()
            if d.get("errcode") != 0:
                return False
            return True
        except Exception as e:
            logger.error("wecom_kf 人工发送异常: %s", e)
            return False

    # ---- 转人工 ----
    async def transfer_to_human(self, external_userid: str) -> bool:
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
                logger.error("wecom_kf 转人工失败: %s", d)
                return False
            logger.info("wecom_kf 已转人工: user=%s", external_userid)
            return True
        except Exception as e:
            logger.error("wecom_kf 转人工异常: %s", e)
            return False

    # ---- 通知人工 ----
    async def notify_human(self, msg: StandardMessage, reply: StandardReply,
                           webhook_url: str) -> None:
        if not webhook_url:
            return
        c = self._get_http()
        intent = reply.meta.intent or "-"
        emotion = reply.meta.emotion_risk or "-"
        status = "⚠️ 已转人工" if reply.need_human else "🤖 AI处理"
        cust_name = msg.customer_name or msg.user_id[:16]
        content = (
            f"📋 企业微信客服对话通知\n"
            f"━━━━━━━━━━━━━\n"
            f"👤 客户：{cust_name}\n"
            f"❓ 问题：{msg.content[:100]}\n"
            f"🤖 AI回复：{reply.content[:200]}\n"
            f"📊 意图：{intent} | 情绪：{emotion}\n"
            f"{status}\n"
            f"━━━━━━━━━━━━━\n"
            f"平台：企业微信客服（多场景）"
        )
        try:
            r = await c.post(webhook_url, json={
                "msgtype": "text",
                "text": {"content": content},
            })
            d = r.json()
            if d.get("errcode") != 0:
                logger.warning("wecom_kf 群机器人通知失败: %s", d)
            else:
                logger.info("wecom_kf 已通知人工: user=%s intent=%s", msg.user_id, intent)
        except Exception as e:
            logger.warning("wecom_kf 群机器人通知异常: %s", e)

    def start(self, on_message):
        raise NotImplementedError("企业微信客服由 webhook 回调驱动，请用 webhook 服务")
