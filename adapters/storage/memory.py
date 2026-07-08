"""adapters.storage.memory — 内存存储桩（M0 自测用，无需飞书凭据）。

实现 StorageInterface，把记录存内存并打印。真实飞书实现见 bitable.py（M1）。
本层不 import 任何平台 SDK（RULE-1）。
"""
from __future__ import annotations

from typing import List, Dict

from core.models import Conversation, MessageRecord, UserRecord


class MemoryStorage:
    def __init__(self):
        self.conversations: Dict[str, Conversation] = {}
        self.messages: List[MessageRecord] = []
        self.users: Dict[str, UserRecord] = {}

    async def save_conversation(self, c: Conversation) -> None:
        self.conversations[c.session_id] = c
        print(f"  [存储] 会话 {c.session_id} status={c.status.value} intent={c.intent}")

    async def save_message(self, m: MessageRecord) -> None:
        self.messages.append(m)
        print(f"  [存储] 消息 {m.direction.value}: {m.content[:20]}")

    async def upsert_user(self, u: UserRecord) -> None:
        self.users[u.user_id] = u

    async def get_session_history(self, session_id: str) -> List[MessageRecord]:
        return [m for m in self.messages if m.session_id == session_id]
