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
from core.logger import setup_logging, get_logger
from agent.impl import SelfHostedAgent
from adapters.storage.memory import MemoryStorage

load_dotenv()
setup_logging()

logger = get_logger(__name__)


def build_platform():
    """按配置注入平台适配器。"""
    which = os.getenv("PLATFORM_ADAPTER", "mock")
    if which == "wxauto":
        from adapters.platform.wxauto_adapter import WxautoAdapter
        return WxautoAdapter()
    from adapters.platform.mock import MockPlatformAdapter
    return MockPlatformAdapter()


def build_storage():
    """按配置注入存储。有飞书凭据→飞书客服表(一问一答一行)；否则→内存桩。"""
    if os.getenv("FEISHU_APP_ID"):
        from adapters.storage.bitable_cs import BitableCSStorage
        return BitableCSStorage()
    return MemoryStorage()


async def process_one(msg: StandardMessage, agent, storage, platform) -> None:
    """一条消息的四步主干处理（两种平台模式共用，零重复）。"""
    logger.info("用户(%s): %s", msg.user_id, msg.content)

    # ①② 调智能体：内部调 LLM，出回复 + meta 标签
    reply = await agent.handle(msg)

    # ③ 落库：飞书客服表按"一问一答一行"写；内存桩按消息级写
    if hasattr(storage, "save_qa"):
        ok = await storage.save_qa(msg, reply)
        logger.info("[存储] 写飞书表 %s  意图=%s 情绪=%s 转人工=%s",
                    '✅' if ok else '❌',
                    reply.meta.intent, reply.meta.emotion_risk, reply.need_human)
    else:
        await storage.save_message(MessageRecord(
            msg_id=msg.msg_id, session_id=msg.session_id, direction=Direction.IN,
            msg_type=msg.msg_type, content=msg.content, created_at=msg.timestamp))
        await storage.save_message(MessageRecord(
            msg_id=f"{msg.msg_id}-r", session_id=msg.session_id, direction=Direction.OUT,
            msg_type=reply.msg_type, content=reply.content,
            created_at=int(time.time() * 1000)))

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
        logger.info("监听微信中… (Ctrl+C 退出)\n")
        await loop.run_in_executor(None, platform.start, on_message)
    else:
        # mock：同步收集预设消息后逐条处理
        inbox: list[StandardMessage] = []
        platform.start(inbox.append)
        for msg in inbox:
            await process_one(msg, agent, storage, platform)


if __name__ == "__main__":
    asyncio.run(main())
