"""core.storage_interface — 存储契约（AGENT_SPEC §2.5）。

存储已定：飞书多维表格 Bitable。实现放 adapters/storage/bitable.py。
预留 DB 实现（adapters/storage/db.py）。本层不感知平台细节（RULE-1）。
"""
from __future__ import annotations

from typing import Protocol, List

from .models import Conversation, MessageRecord, UserRecord


class StorageInterface(Protocol):
    async def save_conversation(self, c: Conversation) -> None:
        ...

    async def save_message(self, m: MessageRecord) -> None:
        ...

    async def upsert_user(self, u: UserRecord) -> None:
        ...

    async def get_session_history(self, session_id: str) -> List[MessageRecord]:
        """供多轮上下文。"""
        ...
