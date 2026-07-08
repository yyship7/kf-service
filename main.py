"""main — 主干装配入口（AGENT_SPEC §0 / §4）。

四步主干：
  平台消息 → [agent] 调LLM出回复+meta标签 → [storage] 落库 → [platform] 回发用户

装配处是唯一决定"注入哪个 adapter"的地方——换平台/换存储只改这里的注入，
agent 与 storage 代码 0 改动（RULE-5）。
"""
from __future__ import annotations

import asyncio
import os
import time

from dotenv import load_dotenv

from core.models import (StandardMessage, MessageRecord, Conversation, UserRecord,
                         Direction, ConvStatus, ResolvedBy)
from agent.impl import SelfHostedAgent
from adapters.platform.mock import MockPlatformAdapter
from adapters.storage.memory import MemoryStorage

load_dotenv()


def build_platform():
    """按配置注入平台适配器。mock=本地假消息；personal_wechat=M1 实现。"""
    which = os.getenv("PLATFORM_ADAPTER", "mock")
    if which == "personal_wechat":
        from adapters.platform.personal_wechat import PersonalWechatAdapter
        return PersonalWechatAdapter()
    return MockPlatformAdapter()


def build_storage():
    """按配置注入存储。有飞书凭据→bitable；否则→内存桩。"""
    if os.getenv("FEISHU_APP_ID"):
        from adapters.storage.bitable import BitableStorage
        return BitableStorage()
    return MemoryStorage()


async def main():
    platform = build_platform()
    storage = build_storage()
    agent = SelfHostedAgent()

    print(f"=== 智能客服 demo (M0) ===")
    print(f"平台适配器: {type(platform).__name__} | 存储: {type(storage).__name__} "
          f"| 智能体: {type(agent).__name__}\n")

    inbox: list[StandardMessage] = []
    platform.start(lambda m: inbox.append(m))  # mock 会同步塞入预设消息

    for msg in inbox:
        print(f"用户: {msg.content}")

        # 首次见到用户 → upsert
        await storage.upsert_user(UserRecord(
            user_id=msg.user_id, platform_openid=f"openid-{msg.user_id}",
            first_seen=msg.timestamp))

        # 上行消息落库
        await storage.save_message(MessageRecord(
            msg_id=msg.msg_id, session_id=msg.session_id, direction=Direction.IN,
            msg_type=msg.msg_type, content=msg.content, created_at=msg.timestamp))

        # 第①②步：调智能体（内部调 LLM，出回复+meta 标签）
        t0 = time.time()
        reply = await agent.handle(msg)
        latency = int((time.time() - t0) * 1000)

        # 第③步：回复与会话落库（打标结果来自 reply.meta）
        await storage.save_message(MessageRecord(
            msg_id=f"{msg.msg_id}-r", session_id=msg.session_id, direction=Direction.OUT,
            msg_type=reply.msg_type, content=reply.content,
            created_at=int(time.time() * 1000), latency_ms=latency))
        await storage.save_conversation(Conversation(
            session_id=msg.session_id, user_id=msg.user_id, platform=msg.platform,
            started_at=msg.timestamp, intent=reply.meta.intent,
            status=ConvStatus.HANDOFF if reply.need_human else ConvStatus.RESOLVED,
            resolved_by=ResolvedBy.HUMAN if reply.need_human else ResolvedBy.AGENT))

        # 第④步：回发用户
        await platform.send(reply)
        print()


if __name__ == "__main__":
    asyncio.run(main())
