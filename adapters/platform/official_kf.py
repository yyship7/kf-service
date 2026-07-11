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
"""
from __future__ import annotations

import os
import json
import time
from pathlib import Path
from typing import List, Optional

import httpx

from core.models import StandardMessage, StandardReply, Platform, MsgType
from core.platform_interface import SendResult

_QYAPI = "https://qyapi.weixin.qq.com/cgi-bin"
_CURSOR_FILE = Path(__file__).parent.parent.parent / ".kf_cursor"  # cursor 持久化


class OfficialKfAdapter:
    def __init__(self):
        self.corp_id = os.getenv("WEIXIN_CORP_ID", "")
        self.secret = os.getenv("WEIXIN_KF_SECRET", "")
        self.open_kfid = os.getenv("WEIXIN_KF_OPEN_KFID", "")
        self._token: Optional[str] = None
        self._token_exp = 0.0

    # ---- access_token ----
    async def get_access_token(self) -> str:
        if self._token and time.time() < self._token_exp:
            return self._token
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{_QYAPI}/gettoken",
                            params={"corpid": self.corp_id, "corpsecret": self.secret})
            d = r.json()
            if d.get("errcode") != 0:
                raise RuntimeError(f"gettoken 失败: {d}")
            self._token = d["access_token"]
            self._token_exp = time.time() + d.get("expires_in", 7200) - 120
            return self._token

    # ---- cursor 持久化 ----
    def _load_cursor(self) -> str:
        try:
            return _CURSOR_FILE.read_text().strip()
        except FileNotFoundError:
            return ""

    def _save_cursor(self, cursor: str) -> None:
        if cursor:
            _CURSOR_FILE.write_text(cursor)

    # ---- 拉消息：收到回调后调用 ----
    async def fetch_new_messages(self, callback_token: str = "") -> List[StandardMessage]:
        """用 sync_msg 增量拉取新消息，转成 StandardMessage 列表。"""
        token = await self.get_access_token()
        cursor = self._load_cursor()
        out: List[StandardMessage] = []
        async with httpx.AsyncClient(timeout=20) as c:
            while True:
                body = {"limit": 1000, "open_kfid": self.open_kfid}
                if cursor:
                    body["cursor"] = cursor
                if callback_token:
                    body["token"] = callback_token
                r = await c.post(f"{_QYAPI}/kf/sync_msg",
                                 params={"access_token": token}, json=body)
                d = r.json()
                if d.get("errcode") != 0:
                    print(f"  [sync_msg 失败] {d}")
                    break
                for m in d.get("msg_list", []):
                    # 只处理客户发来的文本(origin=3=客户回复)
                    if m.get("origin") == 3 and m.get("msgtype") == "text":
                        out.append(StandardMessage(
                            msg_id=m["msgid"],
                            session_id=m["external_userid"],  # 每个客户=一个会话
                            user_id=m["external_userid"],
                            platform=Platform.OFFICIAL_KF,
                            msg_type=MsgType.TEXT,
                            content=m.get("text", {}).get("content", ""),
                            timestamp=int(m.get("send_time", time.time())) * 1000,
                        ))
                cursor = d.get("next_cursor", cursor)
                self._save_cursor(cursor)
                if d.get("has_more") != 1:
                    break
        return out

    # ---- 发消息 ----
    async def send(self, reply: StandardReply) -> SendResult:
        token = await self.get_access_token()
        t0 = time.time()
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{_QYAPI}/kf/send_msg", params={"access_token": token},
                             json={"touser": reply.session_id, "open_kfid": self.open_kfid,
                                   "msgtype": "text", "text": {"content": reply.content}})
            d = r.json()
            ms = int((time.time() - t0) * 1000)
            if d.get("errcode") != 0:
                return SendResult(ok=False, latency_ms=ms, error=str(d))
            return SendResult(ok=True, latency_ms=ms)

    # PlatformAdapter.start 对官方客服不适用（回调驱动），留空实现以满足接口
    def start(self, on_message):
        raise NotImplementedError("官方客服由 webhook 回调驱动，请用 webhook 服务，勿直接 start()")
