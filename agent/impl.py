"""agent.impl — 自建智能体实现（唯一允许 import LLM SDK 的文件，RULE-6）。

知识库策略(demo)：把 knowledge/ 下的知识全量拼进 system prompt，不做 RAG。
打标策略：一次 LLM 调用同时产出回复与标签，解析进 StandardReply.meta。

动态配置：模型/温度/额外人设/关联人工策略从 admin_config.json 读取（管理页可改），
    每次 handle 时重新加载，改完即时生效、无需重启。
LLM key 缺失时走规则桩(_rule_based)可离线跑通主干。
"""
from __future__ import annotations

import os
import json
from pathlib import Path
from typing import List

from core.models import StandardMessage, StandardReply, ReplyMeta, MsgType, ModelInfo
from admin.config_store import load_config

_PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "system.txt"
_KNOWLEDGE_DIR = Path(__file__).parent.parent / "knowledge"


class SelfHostedAgent:
    """实现 AgentInterface 协议。配置每次 handle 动态读，管理页改完即时生效。"""

    def __init__(self):
        self.api_key = os.getenv("LLM_API_KEY", "")
        self.base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
        # model/temperature 从配置动态读，这里给个初值仅供 list_models 显示
        cfg = load_config()
        self.model = cfg["agent"].get("model", os.getenv("LLM_MODEL", "gpt-4o-mini"))

    def _build_system_prompt(self, cfg: dict) -> str:
        """动态构建 system prompt：基础人设 + 管理页自定义人设 + 全量知识库 + 关联人工策略。"""
        base = _PROMPT_PATH.read_text(encoding="utf-8") if _PROMPT_PATH.exists() else ""

        extra = (cfg.get("agent", {}) or {}).get("extra_persona", "").strip()
        if extra:
            base += f"\n\n== 自定义人设 ==\n{extra}"

        # 知识全量塞入（demo 不做 RAG），支持 .md/.txt
        knowledge = ""
        if _KNOWLEDGE_DIR.exists():
            for f in sorted(_KNOWLEDGE_DIR.glob("*")):
                if f.suffix.lower() in (".md", ".txt") and f.is_file():
                    knowledge += f"\n\n# {f.stem}\n{f.read_text(encoding='utf-8', errors='ignore')}"
        if knowledge:
            base += "\n\n== 知识库 ==" + knowledge

        # 关联人工策略：告诉 AI 何时给出人工联系方式
        ho = cfg.get("handoff", {}) or {}
        if ho.get("enabled") and ho.get("contact_value"):
            kws = "、".join(ho.get("trigger_keywords", []))
            base += (f"\n\n== 转人工策略 ==\n"
                     f"当用户涉及以下情况时（{kws}），或你无法准确回答时，"
                     f"need_human 置为 true，并在回复中引导用户联系人工："
                     f"{ho.get('contact_type')}：{ho.get('contact_value')}。")
        return base

    async def handle(self, msg: StandardMessage) -> StandardReply:
        if self.api_key:
            return await self._llm_based(msg)
        return self._rule_based(msg)

    def _rule_based(self, msg: StandardMessage) -> StandardReply:
        """离线桩：靠关键词给出回复与标签，验证主干贯通。"""
        text = msg.content
        if "退货" in text or "退款" in text:
            return StandardReply(
                session_id=msg.session_id, content="退货需转人工客服为您处理，正在为您接入。",
                need_human=True,
                meta=ReplyMeta(intent="售后", confidence=0.9, is_fallback=False))
        if "发货" in text:
            return StandardReply(
                session_id=msg.session_id, content="正常情况下付款后 48 小时内发货。",
                meta=ReplyMeta(intent="物流", confidence=0.85))
        if "有货" in text or "库存" in text:
            return StandardReply(
                session_id=msg.session_id, content="该商品有货，可以直接下单哦。",
                meta=ReplyMeta(intent="其他", confidence=0.8))
        return StandardReply(
            session_id=msg.session_id, content="您好，请问有什么可以帮您？",
            meta=ReplyMeta(intent="其他", confidence=0.3, is_fallback=True))

    async def _llm_based(self, msg: StandardMessage) -> StandardReply:
        """真实 LLM：一次调用同时返回回复与全部标签(JSON)。
        意图/情绪必须从飞书表固定选项里选，避免单选字段写入失败。
        model/temperature/prompt 每次动态读配置。"""
        from openai import AsyncOpenAI
        cfg = load_config()
        model = (cfg.get("agent", {}) or {}).get("model") or self.model
        temperature = (cfg.get("agent", {}) or {}).get("temperature", 0.7)
        system_prompt = self._build_system_prompt(cfg)

        client = AsyncOpenAI(api_key=self.api_key, base_url=self.base_url)
        resp = await client.chat.completions.create(
            model=model,
            temperature=temperature,
            messages=[
                {"role": "system", "content": system_prompt +
                 "\n\n严格输出 JSON，字段与取值约束："
                 "reply(给用户的回复文本)；"
                 "intent(意图，只能从[咨询价格,投诉,售后,物流,其他]中选一个)；"
                 "confidence(0-1)；"
                 "need_human(bool，投诉/退货/无法处理等敏感诉求为true)；"
                 "is_fallback(bool，是否走了兜底)；"
                 "summary(一句话会话总结)；"
                 "emotion_risk(情绪风险，只能从[正常,不满,需预警]中选一个)"},
                {"role": "user", "content": msg.content},
            ],
            response_format={"type": "json_object"},
        )
        data = json.loads(resp.choices[0].message.content)
        return StandardReply(
            session_id=msg.session_id, content=data.get("reply", ""),
            need_human=data.get("need_human", False),
            meta=ReplyMeta(intent=data.get("intent"),
                           confidence=data.get("confidence"),
                           is_fallback=data.get("is_fallback", False),
                           summary=data.get("summary"),
                           emotion_risk=data.get("emotion_risk")))

    async def set_model(self, model_id: str) -> None:
        self.model = model_id

    async def list_available_models(self) -> List[ModelInfo]:
        return [ModelInfo(model_id=self.model, display_name=self.model, provider="self-hosted")]
