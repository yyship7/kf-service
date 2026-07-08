"""adapters.platform.mock — 本地假消息平台适配器（M0 自测用）。

无需任何微信环境，喂入预设消息即可端到端跑通主干。
这是"唯一感知平台细节的层"的最简实现——但 mock 本身没有平台细节。
真实个人号实现见同目录 personal_wechat.py（M1）。
"""
from __future__ import annotations

import time
from typing import Callable, List, Optional

from core.models import StandardMessage, StandardReply, Platform, MsgType
from core.platform_interface import SendResult


class MockPlatformAdapter:
    """实现 PlatformAdapter 协议。"""

    def __init__(self, scripted_texts: Optional[List[str]] = None):
        # 预设几条用户消息，模拟电商咨询
        self._texts = scripted_texts or [
            "你好，请问这件衣服有货吗？",
            "什么时候能发货？",
            "我要退货，怎么弄？",
        ]
        self._on_message: Optional[Callable[[StandardMessage], None]] = None

    def start(self, on_message: Callable[[StandardMessage], None]) -> None:
        self._on_message = on_message
        session_id = f"mock-sess-{int(time.time())}"
        for i, text in enumerate(self._texts):
            msg = StandardMessage(
                msg_id=f"mock-msg-{i}",
                session_id=session_id,
                user_id="mock-user-001",
                platform=Platform.MOCK,
                msg_type=MsgType.TEXT,
                content=text,
                timestamp=int(time.time() * 1000),
            )
            on_message(msg)

    async def send(self, reply: StandardReply) -> SendResult:
        tag = " [需转人工]" if reply.need_human else ""
        print(f"  → 回复用户: {reply.content}{tag}")
        return SendResult(ok=True, latency_ms=0)
