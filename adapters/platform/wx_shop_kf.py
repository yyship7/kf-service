"""adapters.platform.wx_shop_kf — 微信小店客服 API 适配器。

微信小店客服 API（独立于企业微信客服 kf.weixin.qq.com）：
  文档: https://developers.weixin.qq.com/doc/store/shop/API/kf/
  
机制：
  用户在小店商品页/订单页发消息 → 微信 POST 回调到你的 URL（含加密 XML）
    → 解密拿到消息内容（text/image/event）
    → 过主干 agent 出回复 → 调 send_msg API 回发

与 official_kf（企业微信客服）的区别：
  - 微信小店客服用的是小店专属的 access_token 体系（appid + appsecret）
  - 回调直接推送消息内容（不需要像 official_kf 那样再调 sync_msg 拉取）
  - 不支持 welcome_code 欢迎语机制
  - 不支持 service_state 转人工（转人工需要通过小店后台配置）

API 端点：
  - access_token: https://api.weixin.qq.com/cgi-bin/token
  - 发送消息:     https://api.weixin.qq.com/cgi-bin/kf/send_msg  (小店客服)
  - 回调接收:     POST 到开发者配置的 URL，XML 格式，AES 加密

注意：
  微信小店客服 API 需要在小店后台开通"自研客服"权限，
  部分商家可能遇到 48001 错误（未授权），需联系平台开通白名单。

环境变量：
  WX_SHOP_APPID       — 小店 AppID
  WX_SHOP_APPSECRET   — 小店 AppSecret
  WX_SHOP_CALLBACK_TOKEN   — 回调 Token（自定义）
  WX_SHOP_CALLBACK_AESKEY  — 回调 EncodingAESKey（43位）
"""
from __future__ import annotations

import os
import time
from typing import List, Optional, Set

import httpx

from core.models import StandardMessage, StandardReply, Platform, MsgType
from core.platform_interface import SendResult
from core.logger import get_logger

logger = get_logger(__name__)

_WXAPI = "https://api.weixin.qq.com/cgi-bin"


class WxShopKfAdapter:
    """微信小店客服 API 适配器（CallbackPlatformAdapter 契约）。
    
    与 OfficialKfAdapter 的关键差异：
    1. access_token 用小店 appid + appsecret 换取（非企业 corpid + secret）
    2. 回调直接包含消息内容，无需二次拉取（回调 XML 解密后即得到消息体）
    3. 复用 WeComCrypto 加解密工具（AES-256-CBC 算法相同）
    """

    def __init__(self):
        self.appid = os.getenv("WX_SHOP_APPID", "")
        self.appsecret = os.getenv("WX_SHOP_APPSECRET", "")
        self._token: Optional[str] = None
        self._token_exp: float = 0.0
        self._http: Optional[httpx.AsyncClient] = None
        # 已处理 msg_id 集合（幂等去重）
        self._processed_ids: Set[str] = set()
        self._dedup_max = 5000

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
        return self._http

    async def close(self) -> None:
        if self._http:
            await self._http.aclose()
            self._http = None

    # ---- access_token（小店专属）----
    async def get_access_token(self) -> str:
        """用小店 appid + appsecret 换 access_token，缓存到过期前 120 秒。"""
        if self._token and time.time() < self._token_exp:
            return self._token
        c = self._get_http()
        r = await c.get(f"{_WXAPI}/token", params={
            "grant_type": "client_credential",
            "appid": self.appid,
            "secret": self.appsecret,
        })
        d = r.json()
        if "access_token" not in d:
            raise RuntimeError(f"小店 token 获取失败: {d}")
        self._token = d["access_token"]
        self._token_exp = time.time() + d.get("expires_in", 7200) - 120
        logger.info("微信小店 access_token 刷新成功，有效期 %ss", d.get("expires_in", 7200))
        return self._token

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

    # ---- 解析回调消息（核心）----
    def parse_callback_xml(self, plain_xml: str) -> List[StandardMessage]:
        """解析解密后的回调 XML，提取用户消息，转成 StandardMessage 列表。
        
        微信小店客服回调 XML 结构（解密后）：
        <xml>
          <ToUserName><![CDATA[gh_xxx]]></ToUserName>
          <FromUserName><![CDATA[oxxxx]]></FromUserName>  ← 用户 openid
          <CreateTime>1234567890</CreateTime>
          <MsgType><![CDATA[text]]></MsgType>             ← text/image/event
          <Content><![CDATA[你好]]></Content>             ← 文本内容
          <MsgId>1234567890123456</MsgId>
          <appid><![CDATA[wx_xxx]]></appid>
        </xml>
        
        事件类型 (MsgType=event):
          Event: commkf_send_msg_to_kf  ← 用户发送消息
          msg_type: text/image
          text.content / image.media_id
        """
        import xml.etree.ElementTree as ET

        out: List[StandardMessage] = []
        try:
            root = ET.fromstring(plain_xml)
        except Exception as e:
            logger.error("解析回调XML失败: %s", e)
            return out

        msg_type_raw = root.findtext("MsgType", "")
        from_user = root.findtext("FromUserName", "")
        to_user = root.findtext("ToUserName", "")
        create_time = int(root.findtext("CreateTime", "0") or "0")
        msg_id = root.findtext("MsgId", "") or root.findtext("msg_id", "") or ""

        # 事件型回调（commkf_send_msg_to_kf）
        if msg_type_raw == "event":
            event = root.findtext("Event", "")
            if event != "commkf_send_msg_to_kf":
                logger.debug("非客服消息事件，忽略: event=%s", event)
                return out

            # 事件体内嵌套 msg_type 和消息内容
            inner_msg_type = root.findtext("msg_type", "text")
            msg_id = root.findtext("msg_id", msg_id)

            if not msg_id:
                msg_id = f"shop_{from_user}_{create_time}"

            if self._is_processed(msg_id):
                logger.info("跳过已处理消息 msg_id=%s", msg_id)
                return out

            content = ""
            mtype = MsgType.TEXT

            if inner_msg_type == "text":
                # 文本内容在 text/content 节点
                text_elem = root.find("text")
                if text_elem is not None:
                    content = text_elem.findtext("content", "")
                else:
                    content = root.findtext("content", "")
                mtype = MsgType.TEXT
            elif inner_msg_type == "image":
                image_elem = root.find("image")
                media_id = ""
                if image_elem is not None:
                    media_id = image_elem.findtext("media_id", "")
                else:
                    media_id = root.findtext("media_id", "")
                content = "[图片]"
                mtype = MsgType.IMAGE
            else:
                content = f"[{inner_msg_type}]"
                mtype = MsgType.OTHER

            if not content:
                return out

            out.append(StandardMessage(
                msg_id=msg_id,
                session_id=from_user,  # openid 即会话 ID
                user_id=from_user,
                platform=Platform.WECOM_SHOP_KF,
                msg_type=mtype,
                content=content,
                timestamp=create_time * 1000,
            ))
            logger.info("小店客服消息: user=%s content=%s msg_id=%s",
                        from_user, content[:30], msg_id)
            return out

        # 普通文本消息（非事件包装）
        if not msg_id:
            msg_id = f"shop_{from_user}_{create_time}"

        if self._is_processed(msg_id):
            return out

        content = root.findtext("Content", "")
        if not content:
            return out

        mtype = MsgType.TEXT
        if msg_type_raw == "image":
            content = "[图片]"
            mtype = MsgType.IMAGE

        out.append(StandardMessage(
            msg_id=msg_id,
            session_id=from_user,
            user_id=from_user,
            platform=Platform.WECOM_SHOP_KF,
            msg_type=mtype,
            content=content,
            timestamp=create_time * 1000,
        ))
        logger.info("小店客服消息(直传): user=%s content=%s", from_user, content[:30])
        return out

    # ---- 回调驱动：fetch_new_messages ----
    async def fetch_new_messages(self, callback_token: str = "") -> List[StandardMessage]:
        """CallbackPlatformAdapter 契约方法。
        
        对于微信小店客服，回调 XML 解密后已包含消息内容，
        不需要像 official_kf 那样再调 sync_msg 拉取。
        
        本方法在 webhook 收到回调时被调用，但由于消息内容已在回调中，
        实际解析在 parse_callback_xml 中完成，webhook 层会直接使用解析结果。
        
        这里保留接口兼容性，返回空列表（实际消息由 webhook 层直接从 XML 提取）。
        """
        return []

    # ---- 发送消息 ----
    async def send(self, reply: StandardReply) -> SendResult:
        """通过微信小店客服 API 发送消息给用户。
        
        接口: POST https://api.weixin.qq.com/cgi-bin/kf/send_msg
        {
          "touser": "openid",
          "msgtype": "text",
          "text": {"content": "回复内容"}
        }
        """
        token = await self.get_access_token()
        t0 = time.time()
        c = self._get_http()
        try:
            body = {
                "touser": reply.session_id,
                "msgtype": "text",
                "text": {"content": reply.content},
            }
            r = await c.post(
                f"{_WXAPI}/kf/send_msg",
                params={"access_token": token},
                json=body,
            )
            d = r.json()
            ms = int((time.time() - t0) * 1000)
            if d.get("errcode", 0) != 0:
                logger.error("小店客服 send_msg 失败: %s", d)
                return SendResult(ok=False, latency_ms=ms, error=str(d))
            logger.info("小店客服回复成功: user=%s latency=%sms", reply.session_id, ms)
            return SendResult(ok=True, latency_ms=ms)
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            logger.error("小店客服 send_msg 网络异常: %s", e)
            return SendResult(ok=False, latency_ms=ms, error=str(e))

    # ---- 人工直接发消息 ----
    async def send_text(self, openid: str, content: str) -> bool:
        """人工通过管理后台直接向客户发消息。"""
        token = await self.get_access_token()
        c = self._get_http()
        try:
            r = await c.post(
                f"{_WXAPI}/kf/send_msg",
                params={"access_token": token},
                json={
                    "touser": openid,
                    "msgtype": "text",
                    "text": {"content": content},
                },
            )
            d = r.json()
            if d.get("errcode", 0) != 0:
                logger.error("小店客服人工发送失败: %s", d)
                return False
            logger.info("小店客服人工发送成功: user=%s", openid)
            return True
        except Exception as e:
            logger.error("小店客服人工发送异常: %s", e)
            return False

    # ---- 转人工（通过小店后台配置，API 不直接支持）----
    async def transfer_to_human(self, openid: str) -> bool:
        """微信小店客服 API 目前不支持通过 API 转人工。
        转人工需在小店后台配置"客服接待人员"，API 仅负责消息收发。
        此方法返回 False 并记录日志，供 webhook 层判断是否走备用通知渠道。"""
        logger.warning("微信小店客服 API 不支持直接转人工，请在小店后台配置接待人员。user=%s", openid)
        return False

    # ---- 通知人工（企业微信群机器人，与 official_kf 共用机制）----
    async def notify_human(self, msg: StandardMessage, reply: StandardReply,
                           webhook_url: str) -> None:
        """通过企业微信群机器人推送对话摘要。"""
        if not webhook_url:
            return
        c = self._get_http()
        intent = reply.meta.intent or "-"
        emotion = reply.meta.emotion_risk or "-"
        status = "⚠️ 已通知人工" if reply.need_human else "🤖 AI处理"
        cust_name = msg.customer_name or msg.user_id[:16]
        content = (
            f"📋 小店客服对话通知\n"
            f"━━━━━━━━━━━━━\n"
            f"👤 客户：{cust_name}\n"
            f"❓ 问题：{msg.content[:100]}\n"
            f"🤖 AI回复：{reply.content[:200]}\n"
            f"📊 意图：{intent} | 情绪：{emotion}\n"
            f"{status}\n"
            f"━━━━━━━━━━━━━\n"
            f"平台：微信小店客服"
        )
        try:
            r = await c.post(webhook_url, json={
                "msgtype": "text",
                "text": {"content": content},
            })
            d = r.json()
            if d.get("errcode") != 0:
                logger.warning("小店客服群机器人通知失败: %s", d)
            else:
                logger.info("小店客服已通知人工: user=%s intent=%s", msg.user_id, intent)
        except Exception as e:
            logger.warning("小店客服群机器人通知异常: %s", e)

    # ---- 获取客户信息（微信小店客服暂无独立客户信息接口）----
    async def get_customer_info(self, openid: str) -> dict:
        """微信小店客服 API 目前没有独立的客户信息查询接口。
        客户信息需通过小店订单 API 或外部联系人 API 获取。
        返回空 dict，不影响主流程。"""
        return {}

    # start() 不适用于回调驱动型适配器
    def start(self, on_message):
        raise NotImplementedError("微信小店客服由 webhook 回调驱动，请用 webhook 服务，勿直接 start()")
