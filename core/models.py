"""core.models — 平台无关的数据契约（M0 冻结）。

对应 AGENT_SPEC §2.1/§2.2/§3。任何平台的消息进入 Agent 前，必须先被 adapter
转成 StandardMessage；Agent 的输出必须是 StandardReply，由 adapter 转回平台格式。

本模块不依赖任何平台 SDK（RULE-1）。
"""
from __future__ import annotations

from enum import Enum
from typing import Optional, List, Literal

from pydantic import BaseModel, Field


# ---- 枚举 ----

class Platform(str, Enum):
    MOCK = "mock"
    PERSONAL_WECHAT = "personal_wechat"
    OFFICIAL_KF = "official_kf"
    WECOM_KF = "wecom_kf"              # 企业微信客服多场景
    WX_SHOP_KF = "wx_shop_kf"          # 微信小店原生客服 API
    WECOM_SHOP_KF = "wecom_shop_kf"    # 历史队列兼容，禁止新消息继续使用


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


class ConversationTurn(BaseModel):
    """已成功发送给客户的历史轮次，供 Agent 恢复多轮上下文。"""
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class StandardMessage(BaseModel):
    msg_id: str
    session_id: str
    user_id: str                      # 内部统一用户ID（非平台openid，由 adapter 映射）
    platform: Platform
    msg_type: MsgType = MsgType.TEXT
    content: str
    raw_ref: Optional[str] = None     # 原始素材引用（图片URL等）
    timestamp: int                    # Unix ms
    # 客户详情（由 adapter 调用微信API获取，可选）
    customer_name: Optional[str] = None   # 客户昵称
    customer_avatar: Optional[str] = None # 客户头像URL
    customer_gender: Optional[int] = None # 客户性别 0-未知 1-男 2-女
    customer_remark: Optional[str] = None      # 客户备注名（externalcontact API）
    customer_tags: Optional[List[str]] = None   # 客户标签列表（externalcontact API）
    # 客户画像（由 webhook 从飞书拉取后注入，供 LLM 个性化回复）
    customer_profile: Optional[dict] = None     # 最近一次画像快照
    # None=调用方未提供持久化历史，可使用 Agent 进程内历史；[]=明确没有历史
    conversation_history: Optional[List[ConversationTurn]] = None


# ---- 下行：标准回复（AGENT_SPEC §2.2）----

class ReplyMeta(BaseModel):
    """供存储/指标用。Agent 一次 LLM 调用顺带产出的标签（打标策略）。"""
    intent: Optional[Literal["咨询价格", "投诉", "售后", "物流", "其他"]] = None
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    is_fallback: bool = False
    summary: Optional[str] = None       # 会话总结（飞书表"会话总结"列）
    emotion_risk: Optional[Literal["正常", "不满", "需预警"]] = None
    # ---- 客户画像标签（由 LLM 在回复时顺带产出，零额外调用成本）----
    purchase_intent: Optional[Literal["高", "中", "低", "无"]] = None
    personality: Optional[Literal["急躁型", "温和型", "犹豫型", "理性型"]] = None
    communication_pref: Optional[Literal["简洁", "详细", "友好", "专业"]] = None
    product_focus: Optional[Literal["价格", "质量", "功能", "服务", "其他"]] = None
    price_sensitivity: Optional[Literal["高", "中", "低"]] = None
    decision_stage: Optional[Literal["认知", "考虑", "对比", "决策", "复购"]] = None
    service_pref: Optional[Literal["自助", "人工", "混合"]] = None
    sentiment: Optional[Literal["积极", "中性", "消极"]] = None


class StandardReply(BaseModel):
    session_id: str
    msg_type: MsgType = MsgType.TEXT
    content: str = Field(min_length=1, max_length=4000)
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