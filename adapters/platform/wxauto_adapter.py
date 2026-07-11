"""adapters.platform.wxauto_adapter — 个人号平台适配器（基于 wxauto）。

⚠️ 定位：仅用于本地 demo 自测，**不作为正式交付方案**。
   已否决其交付资格的三大硬伤（见 vault 踩坑记录）：
     ① 运维脆弱 + 掉线（前台常驻/抢鼠标/被踢需人工扫码，扛不住 7×24）
     ② 收费（后台模式属付费闭源版 wxautox，一码一机，且官方禁止商业集成）
     ③ 数据泄漏 / 安全风险（付费版闭源、消息流经第三方黑盒、需联网注册）
   正式交付走官方微信客服（adapters/platform/official_kf）。

wxauto = 基于 Windows 微信 PC 客户端 UI 自动化的库（非 hook，官方称不封号）。
约束：仅 Windows(10/11) + 微信桌面客户端(4.1.x 用 wxauto4) + Python3.9+；macOS 无法运行。

映射到 PlatformAdapter：
  - start(): 用 wx.AddListenChat 对配置的联系人加监听，wxauto 回调(msg, chat)
            → 转成 StandardMessage → 交给上层 on_message；再 wx.KeepRunning() 阻塞。
  - send():  用 wx.SendMsg(content, who) 回发；who 由 session_id 映射得到。

这是"唯一感知平台细节的层"。上游 agent/storage 不受本文件影响（RULE-1）。
"""
from __future__ import annotations

import os
import time
import hashlib
from typing import Callable, Dict, Optional

from core.models import StandardMessage, StandardReply, Platform, MsgType
from core.platform_interface import SendResult


def _sid(who: str) -> str:
    """由联系人昵称生成稳定 session_id（同一联系人=同一会话）。"""
    return "wx-" + hashlib.md5(who.encode("utf-8")).hexdigest()[:12]


class WxautoAdapter:
    """实现 PlatformAdapter 协议。"""

    def __init__(self, listen_contacts: Optional[list[str]] = None):
        # 要监听的联系人/群昵称；默认从环境变量读逗号分隔列表
        env = os.getenv("WXAUTO_LISTEN", "文件传输助手")
        self.listen_contacts = listen_contacts or [c.strip() for c in env.split(",") if c.strip()]
        self._wx = None
        self._on_message: Optional[Callable[[StandardMessage], None]] = None
        self._sid2who: Dict[str, str] = {}  # session_id → 微信联系人（供 send 回发）

    def start(self, on_message: Callable[[StandardMessage], None]) -> None:
        from wxauto import WeChat            # 仅在真实运行(Windows)时才 import
        from wxauto.msgs import FriendMessage

        self._on_message = on_message
        self._wx = WeChat()

        def _cb(msg, chat):
            # 只处理好友发来的消息，忽略自己发的/系统消息
            if not isinstance(msg, FriendMessage):
                return
            who = getattr(chat, "who", None) or str(chat)
            sid = _sid(who)
            self._sid2who[sid] = who
            std = StandardMessage(
                msg_id=f"{sid}-{int(time.time()*1000)}",
                session_id=sid,
                user_id=who,                 # 个人号阶段用昵称作内部ID；正式版应做映射
                platform=Platform.PERSONAL_WECHAT,
                msg_type=self._map_type(getattr(msg, "type", "text")),
                content=getattr(msg, "content", ""),
                timestamp=int(time.time() * 1000),
            )
            on_message(std)

        for c in self.listen_contacts:
            self._wx.AddListenChat(c, _cb)

        self._wx.KeepRunning()               # 阻塞，持续监听

    async def send(self, reply: StandardReply) -> SendResult:
        who = self._sid2who.get(reply.session_id)
        if not who or self._wx is None:
            return SendResult(ok=False, latency_ms=0, error="unknown session/who")
        t0 = time.time()
        try:
            self._wx.SendMsg(reply.content, who)
            return SendResult(ok=True, latency_ms=int((time.time() - t0) * 1000))
        except Exception as e:               # noqa: BLE001
            return SendResult(ok=False, latency_ms=int((time.time() - t0) * 1000), error=str(e))

    @staticmethod
    def _map_type(t: str) -> MsgType:
        return {"text": MsgType.TEXT, "image": MsgType.IMAGE}.get(t, MsgType.OTHER)
