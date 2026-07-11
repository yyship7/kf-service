"""core.models — 平台无关的数据契约（M0 冻结）。

对应 AGENT_SPEC §2.1/§2.2/§3。任何平台的消息进入 Agent 前，必须先被 adapter
转成 StandardMessage；Agent 的输出必须是 StandardReply，由 adapter 转回平台格式。

本模块不依赖任何平台 SDK（RULE-1）。
"""
from __future__ import annotations

from enum import Enum
from typing import Optional, List

from pydantic import BaseModel, Field


# ---- 枚举 ----

class Platform(str, Enum):
    MOCK = "mock"
    PERSONAL_WECHAT = "personal_wechat"
    OFFICIAL_KF = "official_kf"


class MsgType(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    EMOJI = "emoji"
    OTHER = "other"


class Direction(str, Enum):
    IN = "in"    # 用户 → 系统
    OUT = "out"  # 系统 → 用户


class ConvStatus(str, Enum):
    ACTIVE = "进行中"
    RESOLVED = "已闭环"
    HANDOFF = "已转人工"


class ResolvedBy(str, Enum):
    AGENT = "智能体"
    HUMAN = "人工"


# ---- 上行：标准消息事件（AGENT_SPEC §2.1）----

class StandardMessage(BaseModel):
    msg_id: str
    session_id: str
    user_id: str                      # 内部统一用户ID（非平台openid，由 adapter 映射）
    platform: Platform
    msg_type: MsgType = MsgType.TEXT
    content: str
    raw_ref: Optional[str] = None     # 原始素材引用（图片URL等）
    timestamp: int                    # Unix ms


# ---- 下行：标准回复（AGENT_SPEC §2.2）----

class ReplyMeta(BaseModel):
    """供存储/指标用。Agent 一次 LLM 调用顺带产出的标签（打标策略）。"""
    intent: Optional[str] = None
    confidence: Optional[float] = None
    is_fallback: bool = False
    summary: Optional[str] = None       # 会话总结（飞书表"会话总结"列）
    emotion_risk: Optional[str] = None  # 情绪风险 低/中/高（飞书表"情绪风险"列）


class StandardReply(BaseModel):
    session_id: str
    msg_type: MsgType = MsgType.TEXT
    content: str
    need_human: bool = False          # true = 需转人工
    meta: ReplyMeta = Field(default_factory=ReplyMeta)


# ---- 存储记录结构（AGENT_SPEC §3，映射飞书三张表）----

class Conversation(BaseModel):
    session_id: str
    user_id: str
    platform: Platform
    started_at: int
    ended_at: Optional[int] = None
    intent: Optional[str] = None
    status: ConvStatus = ConvStatus.ACTIVE
    resolved_by: Optional[ResolvedBy] = None
    satisfaction: Optional[str] = None


class MessageRecord(BaseModel):
    msg_id: str
    session_id: str
    direction: Direction
    msg_type: MsgType
    content: str                      # 脱敏后内容
    created_at: int
    latency_ms: Optional[int] = None  # 回复延迟（out 才有）


class UserRecord(BaseModel):
    user_id: str
    platform_openid: str              # 脱敏存储
    first_seen: int
    tags: List[str] = Field(default_factory=list)


class ModelInfo(BaseModel):
    model_id: str
    display_name: str
    provider: str
