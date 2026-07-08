"""core.admin_interface — 智能体管理系统契约（AGENT_SPEC §2.6，系统②·P1）。

给运营/客户配置智能体的后台服务层。只通过下列接口操作，不直接碰底层实现。
"""
from __future__ import annotations

from enum import Enum
from typing import Protocol, List, Optional
from dataclasses import dataclass, field

from .models import ModelInfo, Conversation


class HandoffChannel(str, Enum):
    WECHAT = "wechat"   # 微信通知（客户强需求）
    PHONE = "phone"     # 电话（客户强需求）
    OTHER = "other"


@dataclass
class HandoffTriggers:
    confidence_below: Optional[float] = None  # 置信度低于阈值转人工
    keywords: List[str] = field(default_factory=list)  # 命中关键词转人工
    user_request: bool = True  # 用户主动要求转人工


@dataclass
class HandoffConfig:
    channel: HandoffChannel
    target: str                              # 微信号 / 电话号码 / 其他触达地址
    triggers: HandoffTriggers = field(default_factory=HandoffTriggers)


@dataclass
class KnowledgeDoc:
    id: str
    title: str
    content: str


class AdminService(Protocol):
    # 换模型（转调 AgentInterface）
    async def get_models(self) -> List[ModelInfo]: ...
    async def switch_model(self, model_id: str) -> None: ...

    # 转人工配置 —— 客户强需求：方式含 电话 / 微信
    async def get_handoff_config(self) -> HandoffConfig: ...
    async def set_handoff_config(self, cfg: HandoffConfig) -> None: ...

    # 话术 / 知识
    async def update_fallback_script(self, text: str) -> None: ...
    async def upsert_knowledge(self, doc: KnowledgeDoc) -> None: ...

    # 会话查看
    async def list_conversations(self, **filter) -> List[Conversation]: ...
