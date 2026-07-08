"""core.platform_interface — 平台适配器契约（AGENT_SPEC §2.3）。

每个平台实现一份：mock / personal_wechat / official_kf。
这是唯一允许感知平台细节的层；实现文件放 adapters/platform/。
"""
from __future__ import annotations

from typing import Protocol, Callable
from dataclasses import dataclass

from .models import StandardMessage, StandardReply


@dataclass
class SendResult:
    ok: bool
    latency_ms: int
    error: str | None = None


class PlatformAdapter(Protocol):
    def start(self, on_message: Callable[[StandardMessage], None]) -> None:
        """启动监听。收到平台消息→转成 StandardMessage→交给 on_message 回调。"""
        ...

    async def send(self, reply: StandardReply) -> SendResult:
        """把标准回复转成平台格式并发送。"""
        ...
