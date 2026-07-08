"""core.agent_interface — 智能体契约（AGENT_SPEC §2.4）。

载体已定：自建（Python + 直连 LLM API）。此接口保持载体可替换。
实现放 agent/impl.py，是唯一允许 import LLM SDK 的地方（RULE-6）。

知识库策略(demo)：impl 内把知识全量拼进 system prompt，不做 RAG。
打标策略：handle 内一次 LLM 调用同时产出回复与标签(填入 StandardReply.meta)。
"""
from __future__ import annotations

from typing import Protocol, List

from .models import StandardMessage, StandardReply, ModelInfo


class AgentInterface(Protocol):
    async def handle(self, msg: StandardMessage) -> StandardReply:
        """输入标准消息，产出标准回复（含 meta 标签）。"""
        ...

    async def set_model(self, model_id: str) -> None:
        """切换底层 LLM（供管理系统调用）。自建=改 API 调用的 model 参数。"""
        ...

    async def list_available_models(self) -> List[ModelInfo]:
        ...
