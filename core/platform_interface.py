"""core.platform_interface — 平台适配器契约（AGENT_SPEC §2.3）。

每个平台实现一份：mock / personal_wechat / official_kf。
这是唯一允许感知平台细节的层；实现文件放 adapters/platform/。

改进：区分"轮询型"和"回调型"平台，各自有独立协议。
  - PollingPlatformAdapter：mock / wxauto 等主动监听型，实现 start() 阻塞循环。
  - CallbackPlatformAdapter：official_kf 等回调驱动型，实现 fetch_new_messages()。
  两者都实现 send()。PlatformAdapter 是联合类型。
"""
from __future__ import annotations

from typing import Protocol, Callable, List, runtime_checkable
from dataclasses import dataclass

from .models import StandardMessage, StandardReply


@dataclass
class SendResult:
    ok: bool
    latency_ms: int
    error: str | None = None


@runtime_checkable
class PollingPlatformAdapter(Protocol):
    """轮询/主动监听型平台（mock / wxauto）。
    start() 阻塞执行，收到消息后回调 on_message。"""

    def start(self, on_message: Callable[[StandardMessage], None]) -> None:
        """启动监听。收到平台消息→转成 StandardMessage→交给 on_message 回调。"""
        ...

    async def send(self, reply: StandardReply) -> SendResult:
        """把标准回复转成平台格式并发送。"""
        ...


@runtime_checkable
class CallbackPlatformAdapter(Protocol):
    """回调驱动型平台（official_kf）。
    不实现 start()，由 webhook 服务在收到回调时调 fetch_new_messages()。"""

    async def fetch_new_messages(self, callback_token: str = "") -> List[StandardMessage]:
        """收到平台回调后，主动拉取新消息。"""
        ...

    async def send(self, reply: StandardReply) -> SendResult:
        """把标准回复转成平台格式并发送。"""
        ...


# 联合类型：任意一种平台适配器
PlatformAdapter = PollingPlatformAdapter | CallbackPlatformAdapter
