"""main — 主干装配入口（AGENT_SPEC §0 / §4）。

四步主干：
  平台消息 → [agent] 调LLM出回复+meta标签 → [storage] 落库 → [platform] 回发用户

装配处是唯一决定"注入哪个 adapter"的地方——换平台/换存储只改这里的注入，
agent 与 storage 代码 0 改动（RULE-5）。

平台适配器（PLATFORM_ADAPTER 环境变量）：
  - mock    ：本地假消息，离线跑通（默认）
  - wxauto  ：个人号，基于 Windows 微信 UI 自动化（仅 Windows 可运行）
"""
from __future__ import annotations

import asyncio
import os
import time

from dotenv import load_dotenv

from core.models import (StandardMessage, MessageRecord, Conversation, UserRecord,
                         Direction, ConvStatus, ResolvedBy)
from agent.impl import SelfHostedAgent
from adapters.storage.memory import MemoryStorage

load_dotenv()


def build_platform():
    """按配置注入平台适配器。"""
    which = os.getenv("PLATFORM_ADAPTER", "mock")
    if which == "wxauto":
        from adapters.platform.wxauto_adapter import WxautoAdapter
        return WxautoAdapter()
    from adapters.platform.mock import MockPlatformAdapter
    return MockPlatformAdapter()


def build_storage():
    """按配置注入存储。有飞书凭据→bitable；否则→内存桩。"""
    if os.getenv("FEISHU_APP_ID"):
        from adapters.storage.bitable import BitableStorage
        return BitableStorage()
    return MemoryStorage()


async def process_one(msg: StandardMessage, agent, storage, platform) -> None:
    """一条消息的四步主干处理（两种平台模式共用，零重复）。"""
    print(f"用户({msg.user_id}): {msg.content}")

    await storage.upsert_user(UserRecord(
        user_id=msg.user_id, platform_openid=f"openid-{msg.user_id}",
        first_seen=msg.timestamp))
    await storage.save_message(MessageRecord(
        msg_id=msg.msg_id, session_id=msg.session_id, direction=Direction.IN,
        msg_type=msg.msg_type, content=msg.content, created_at=msg.timestamp))

    # ①② 调智能体：内部调 LLM，出回复 + meta 标签
    t0 = time.time()
    reply = await agent.handle(msg)
    latency = int((time.time() - t0) * 1000)

    # ③ 落库（打标结果来自 reply.meta）
    await storage.save_message(MessageRecord(
        msg_id=f"{msg.msg_id}-r", session_id=msg.session_id, direction=Direction.OUT,
        msg_type=reply.msg_type, content=reply.content,
        created_at=int(time.time() * 1000), latency_ms=latency))
    await storage.save_conversation(Conversation(
        session_id=msg.session_id, user_id=msg.user_id, platform=msg.platform,
        started_at=msg.timestamp, intent=reply.meta.intent,
        status=ConvStatus.HANDOFF if reply.need_human else ConvStatus.RESOLVED,
        resolved_by=ResolvedBy.HUMAN if reply.need_human else ResolvedBy.AGENT))

    # ④ 回发用户
    await platform.send(reply)
    print()


async def main():
    platform = build_platform()
    storage = build_storage()
    agent = SelfHostedAgent()

    print("=== 智能客服 demo ===")
    print(f"平台: {type(platform).__name__} | 存储: {type(storage).__name__} "
          f"| 智能体: {type(agent).__name__}\n")

    loop = asyncio.get_running_loop()

    # wxauto 的回调是同步的、且 KeepRunning() 阻塞——用线程执行器跑它，
    # 回调里把 async 处理调度回主事件循环，保持四步逻辑统一。
    def on_message(msg: StandardMessage):
        fut = asyncio.run_coroutine_threadsafe(
            process_one(msg, agent, storage, platform), loop)
        fut.result()  # 等这条处理完再回调下一条（客服场景无需并发过度）

    which = os.getenv("PLATFORM_ADAPTER", "mock")
    if which == "wxauto":
        print("监听微信中… (Ctrl+C 退出)\n")
        await loop.run_in_executor(None, platform.start, on_message)
    else:
        # mock：同步收集预设消息后逐条处理
        inbox: list[StandardMessage] = []
        platform.start(inbox.append)
        for msg in inbox:
            await process_one(msg, agent, storage, platform)


if __name__ == "__main__":
    asyncio.run(main())
