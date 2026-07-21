"""agent.impl — 自建智能体实现（唯一允许 import LLM SDK 的文件，RULE-6）。

知识库策略：
  1) 所有支持格式在上传时抽取为文本，按关键词局部检索最相关片段。
  2) 启用 web_search_enabled 时，知识库无答案 → agent-reach Exa 搜索互联网 → 结果拼进上下文。

打标策略：首答只生成回复、交接判断和核心意图；完整画像在发送成功后异步生成。

动态配置：模型/温度/system prompt/额外人设/关联人工策略/搜索开关从 admin_config.json 读取，
    每次 handle 时重新加载，改完即时生效、无需重启。
LLM key 缺失时走规则桩(_rule_based)可离线跑通主干。

健壮性：
    - AsyncOpenAI 客户端按 API Key/Base URL 复用，支持首答与画像并发。
    - LLM 调用设 timeout=15s，失败或空响应自动切换备用模型。
    - JSON 兼容代码围栏与前后说明；标签越界局部降级，不丢弃有效回复。
    - 维护最近 N 轮会话上下文，拼进 messages 提升多轮体验。
    - 仅在用户明确要求联网时调用 agent-reach，搜索失败静默降级。
"""
from __future__ import annotations

import os
import json
import asyncio
import re
import subprocess
import shutil
from pathlib import Path
from typing import List, Dict, Deque, Optional
from collections import deque

from core.models import StandardMessage, StandardReply, ReplyMeta, MsgType, ModelInfo
from admin.config_store import load_config
from admin import kb_store
from core.logger import get_logger

logger = get_logger(__name__)

_PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "system.txt"
_KNOWLEDGE_DIR = Path(__file__).parent.parent / "knowledge"

# 会话上下文：服务端持久化最近 10 轮；CLI 等调用方仍使用进程内历史
_MAX_HISTORY_TURNS = 20          # user+assistant 各一条，共 10 轮
_MAX_HISTORY_TOKENS = 4000       # 历史预算，优先保留最近消息
_MAX_KNOWLEDGE_TOKENS = 6000     # 知识库 token 上限（粗估：1 中文字 ≈ 2 token）
_MAX_SEARCH_RESULTS = 3          # Exa 搜索最多取 3 条结果拼入
_SEARCH_TIMEOUT = 8              # 联网搜索仅用于明确实时查询，超时快速降级
_DEFAULT_MODEL = "deepseek-chat"
_WEB_SEARCH_TRIGGERS = (
    "联网", "上网", "搜索", "网上查", "查一下最新", "帮我查最新",
    "查官网", "查新闻", "查天气",
)
_FACT_LOOKUP_TRIGGERS = (
    "产品", "漆", "价格", "型号", "规格", "用途", "用法", "施工",
    "工艺", "成分", "区别", "对比", "公司", "品牌", "文化", "历史",
)
_QUESTION_TRIGGERS = (
    "什么", "哪些", "怎么", "如何", "多少", "哪种", "哪款", "是否",
    "有没有", "哪里", "介绍", "区别", "对比", "为什么", "为何", "?", "？",
)
_FRUSTRATION_TRIGGERS = (
    "听不懂", "没回答", "答非所问", "不满意", "投诉", "骗子", "垃圾",
    "傻子", "生气", "经理", "赔偿",
)
_FOLLOWUP_PHRASES = (
    "需要进一步核实", "需要核实", "帮您查询", "为您查询", "帮您转给",
    "转给售后同事", "转给相关同事", "转给负责人", "同事接着处理",
)
_KNOWLEDGE_STOP_TERMS = {
    "你们", "我们", "他们", "这个", "那个", "什么", "哪些", "怎么", "如何",
    "一下", "请问", "可以", "有没有", "多少", "时候", "介绍", "了解", "想要",
}

_LEGACY_RETRY_PREFIX = re.compile(
    r"^(?:抱歉|不好意思)[，,。\s]*(?:刚才|上次|之前)(?:的)?(?:回复|回答)"
    r".{0,16}?(?:不完整|不够完整|没(?:有)?说清楚|没说完整|有误|失败)[，,。！!：:\s]*"
)
_IDENTITY_TECH_TERM = (
    r"(?:(?<![A-Za-z])AI(?![A-Za-z])|人工智能|机器人|智能客服|智能助手|"
    r"虚拟客服|大模型|ChatGPT|DeepSeek)"
)
_CUSTOMER_VISIBLE_FORBIDDEN = (
    _LEGACY_RETRY_PREFIX,
    re.compile(r"(?:刚才|上次|上一条|之前|我的)(?:的)?(?:回复|回答).{0,16}(?:不完整|不够完整|没(?:有)?说清楚|没说完整|失败|异常|有误)"),
    re.compile(rf"(?:我是(?:一名|一个)?|作为(?:一名|一个)?|这里是){_IDENTITY_TECH_TERM}", re.I),
    re.compile(rf"{_IDENTITY_TECH_TERM}.{{0,8}}(?:客服|助手|程序|模型|身份)", re.I),
    re.compile(r"我不是(?:真人|人类|人工客服)"),
    re.compile(r"(?:(?<![A-Za-z])AI(?![A-Za-z])|人工智能|大模型|模型|系统|服务器).{0,10}(?:回复|生成|故障|异常|报错|出错|繁忙|维护|不可用|暂时无法)", re.I),
    re.compile(r"(?:内部重试|重新生成|重新回答|重新回复|回复生成|答案生成|可见答复|模型输出|技术原因|技术故障|JSON)", re.I),
    re.compile(r"(?:转|升级)(?:接|到|为)?人工(?:客服)?"),
    re.compile(r"人工客服"),
)

_ANSWER_POLICY = """
== 回答与异常处理规则 ==
1. 你就是龙头国漆客服“小匠”，始终以店铺客服身份自然沟通。不要说自己是 AI、机器人、模型、系统或智能客服，也不要讨论任何技术实现。
2. 必须直接回应用户当前问题，并结合历史理解“这个、刚才、听不懂”等指代；不得只回复欢迎语或重复提问。
3. reply 永远不能为空。资料充分时直接回答；信息不够时自然地说“这个我得再确认一下”，并只问一个必要的澄清问题。
4. 投诉、强烈不满、退换退款或确实无法准确处理时，将 need_human 设为 true。对顾客只说“我帮您转给售后同事/相关同事接着处理”，不要说“转人工、升级人工、人工客服”。
5. 内部重试对顾客完全不可见。直接给出本轮该说的话，绝不评价“刚才、上次或上一条回复”是否完整，也不说“重新生成、重新回答”。只有顾客明确指出服务错误或表达不满时，才根据具体问题自然致歉并立即处理。
6. 不得展示技术故障、模型异常、系统繁忙、内部字段等信息。用户询问身份时，只回答“我是龙头国漆客服小匠，您有什么问题直接跟我说就行。”
7. 不要使用固定开场白，不要连续重复同一句安抚话术。像真人客服一样根据当前问题直接进入内容。
""".strip()

_META_CHOICES = {
    "intent": ({"咨询价格", "投诉", "售后", "物流", "其他"}, "其他"),
    "emotion_risk": ({"正常", "不满", "需预警"}, "正常"),
    "purchase_intent": ({"高", "中", "低", "无"}, None),
    "personality": ({"急躁型", "温和型", "犹豫型", "理性型"}, None),
    "communication_pref": ({"简洁", "详细", "友好", "专业"}, None),
    "product_focus": ({"价格", "质量", "功能", "服务", "其他"}, None),
    "price_sensitivity": ({"高", "中", "低"}, None),
    "decision_stage": ({"认知", "考虑", "对比", "决策", "复购"}, None),
    "service_pref": ({"自助", "人工", "混合"}, None),
    "sentiment": ({"积极", "中性", "消极"}, None),
}

# ── 模型注册表 ──────────────────────────────────────────────
# 每个模型绑定自己的 API Key 和 Base URL，Key 优先从环境变量读取。
# fallback 定义降级链：主模型失败 → 自动切到 fallback 模型。
MODEL_REGISTRY: Dict[str, dict] = {
    "deepseek-v4-flash": {
        "api_key": os.getenv("LLM_API_KEY", os.getenv("DEEPSEEK_API_KEY", "")),
        "base_url": os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1"),
        "display_name": "DeepSeek V4 Flash",
        "fallback": "deepseek-chat",
    },
    "hy3": {
        "api_key": os.getenv("HUNYUAN_API_KEY", ""),
        "base_url": "https://tokenhub.tencentmaas.com/v1",
        "display_name": "腾讯混元3 (Hunyuan 3)",
        "fallback": "deepseek-chat",
    },
    "gpt-4o-mini": {
        "api_key": os.getenv("OPENAI_API_KEY", ""),
        "base_url": "https://api.openai.com/v1",
        "display_name": "GPT-4o Mini",
        "fallback": "deepseek-v4-flash",
    },
    "gpt-4o": {
        "api_key": os.getenv("OPENAI_API_KEY", ""),
        "base_url": "https://api.openai.com/v1",
        "display_name": "GPT-4o",
        "fallback": "gpt-4o-mini",
    },
    "deepseek-chat": {
        "api_key": os.getenv("LLM_API_KEY", os.getenv("DEEPSEEK_API_KEY", "")),
        "base_url": os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1"),
        "display_name": "DeepSeek Chat",
        "fallback": "deepseek-v4-flash",
    },
}


class SelfHostedAgent:
    """实现 AgentInterface 协议。配置每次 handle 动态读，管理页改完即时生效。"""

    def __init__(self):
        self._clients: dict[tuple[str, str], object] = {}
        self._history: Dict[str, Deque[dict]] = {}

    def _get_client(self, api_key: str, base_url: str):
        """按 API Key/Base URL 创建并复用客户端，避免并发任务相互覆盖。"""
        cache_key = (api_key, base_url)
        client = self._clients.get(cache_key)
        if client is None:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=15.0)
            self._clients[cache_key] = client
            logger.info("LLM 客户端已创建: base_url=%s", base_url)
        return client

    @staticmethod
    def _build_model_chain(primary_model: str) -> List[str]:
        """构建模型降级链：主模型 → fallback → fallback's fallback...（防环）"""
        chain: List[str] = []
        visited: set = set()
        current = primary_model
        while current and current not in visited and current in MODEL_REGISTRY:
            chain.append(current)
            visited.add(current)
            current = MODEL_REGISTRY[current].get("fallback")
        return chain

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """粗估 token 数：中文按 2 char/token，英文按 4 char/token 的混合近似。"""
        cn = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
        return cn * 2 + (len(text) - cn) // 4

    def _get_system_prompt(self, cfg: dict) -> str:
        """获取 system prompt：优先用管理页配置的 system_prompt，为空则用 prompts/system.txt。"""
        custom = (cfg.get("agent", {}) or {}).get("system_prompt", "").strip()
        if custom:
            return custom
        return _PROMPT_PATH.read_text(encoding="utf-8") if _PROMPT_PATH.exists() else ""

    def _build_system_prompt(self, cfg: dict, user_query: str) -> tuple[str, bool]:
        """动态构建 system prompt：
        基础人设(配置或文件) + 自定义人设追加 + 局部知识检索 + 转人工策略。"""
        base = self._get_system_prompt(cfg)
        base += "\n\n" + _ANSWER_POLICY

        extra = (cfg.get("agent", {}) or {}).get("extra_persona", "").strip()
        if extra:
            base += f"\n\n== 自定义人设 ==\n{extra}"

        # 局部知识检索：按用户查询关键词匹配知识文件，取相关片段
        knowledge_snippets = self._retrieve_knowledge(user_query)
        if knowledge_snippets:
            k_text = "\n\n".join(knowledge_snippets)
            k_tokens = self._estimate_tokens(k_text)
            if k_tokens > _MAX_KNOWLEDGE_TOKENS:
                max_chars = int(len(k_text) * _MAX_KNOWLEDGE_TOKENS / k_tokens)
                k_text = k_text[:max_chars] + "\n\n[... 知识库内容过长，已截断 ...]"
                logger.warning("知识库 token 估算 %d 超过上限 %d，已截断",
                               k_tokens, _MAX_KNOWLEDGE_TOKENS)
            base += "\n\n== 知识库（局部检索）==\n" + k_text

        # 内部交接策略；客户侧只使用自然的同事交接话术
        ho = cfg.get("handoff", {}) or {}
        if ho.get("enabled"):
            kws = "、".join(ho.get("trigger_keywords", []))
            base += (f"\n\n== 内部交接策略 ==\n"
                     f"当用户涉及以下情况时（{kws}），或你无法准确回答时，"
                     "将 need_human 置为 true。对顾客自然地说你会转给售后同事、相关同事或负责人接着处理，"
                     "绝不出现“人工客服、转人工、升级人工”等内部说法。")
            if not ho.get("auto_transfer") and ho.get("contact_value"):
                base += (f"平台不能自动交接时，可补充联系方式："
                         f"{ho.get('contact_type')}：{ho.get('contact_value')}。")
        return base, bool(knowledge_snippets)

    @staticmethod
    def _knowledge_terms(query: str) -> set[str]:
        """从无空格中文问句中提取2至4字片段，避免把整句连标点当成一个关键词。"""
        terms: set[str] = set()
        for chunk in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", query.lower()):
            if re.fullmatch(r"[a-z0-9]+", chunk):
                if len(chunk) >= 2:
                    terms.add(chunk)
                continue
            if 2 <= len(chunk) <= 6 and chunk not in _KNOWLEDGE_STOP_TERMS:
                terms.add(chunk)
            for width in (2, 3, 4):
                for index in range(max(0, len(chunk) - width + 1)):
                    term = chunk[index:index + width]
                    if term not in _KNOWLEDGE_STOP_TERMS:
                        terms.add(term)
        return terms

    def _retrieve_knowledge(self, query: str) -> List[str]:
        """在所有已成功抽取的知识文档中按关键词匹配相关段落。"""
        if not _KNOWLEDGE_DIR.exists():
            return []
        scored: list[tuple[int, str]] = []
        keywords = self._knowledge_terms(query)
        if not keywords:
            return []

        if _KNOWLEDGE_DIR.resolve() == kb_store._KB_DIR.resolve():
            documents = kb_store.iter_search_documents()
        else:
            documents = (
                (f.stem, f.read_text(encoding="utf-8", errors="ignore"))
                for f in sorted(_KNOWLEDGE_DIR.glob("*"))
                if f.suffix.lower() in (".md", ".txt") and f.is_file()
            )
        for title, text in documents:
            paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
            for para in paragraphs:
                haystack = f"{title}\n{para}".lower()
                matched = [term for term in keywords if term in haystack]
                if matched:
                    score = sum(len(term) ** 2 for term in matched)
                    scored.append((score, f"# {title}\n{para[:800]}"))
        scored.sort(key=lambda item: item[0], reverse=True)
        snippets = [snippet for _, snippet in scored[:10]]
        logger.info("知识检索: query_len=%d terms=%d hits=%d", len(query), len(keywords), len(snippets))
        return snippets

    async def _web_search(self, query: str) -> Optional[str]:
        """调用 agent-reach Exa 搜索互联网，返回搜索结果摘要。
        使用 mcporter call 命令调 Exa MCP。
        失败时返回 None，不影响主流程。"""
        mcporter = shutil.which("mcporter")
        if not mcporter:
            logger.warning("mcporter 未安装，web_search 不可用")
            return None
        try:
            # 在线程池中跑 subprocess，避免阻塞事件循环
            proc = await asyncio.create_subprocess_exec(
                mcporter, "call",
                f"exa.web_search_exa(query: {json.dumps(query, ensure_ascii=False)}, numResults: {_MAX_SEARCH_RESULTS})",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_SEARCH_TIMEOUT)
            if proc.returncode != 0:
                logger.warning("Exa 搜索失败: %s", stderr.decode()[:200])
                return None
            result = stdout.decode("utf-8", errors="ignore").strip()
            if not result:
                return None
            logger.info("Exa 搜索成功，结果长度 %d", len(result))
            return result[:3000]  # 截断防止 token 爆炸
        except asyncio.TimeoutError:
            logger.warning("Exa 搜索超时（%ds）", _SEARCH_TIMEOUT)
            return None
        except Exception as e:
            logger.warning("Exa 搜索异常: %s", e)
            return None

    @staticmethod
    def _should_web_search(query: str) -> bool:
        """只有用户明确要求联网或问题明显依赖实时信息时才进入慢速搜索路径。"""
        text = query.strip().lower()
        return any(trigger in text for trigger in _WEB_SEARCH_TRIGGERS)

    @staticmethod
    def _should_lookup_facts(query: str) -> bool:
        """本地知识未命中时，仅对明确的店铺事实问题查询官网。"""
        text = query.strip().lower()
        return (any(trigger in text for trigger in _FACT_LOOKUP_TRIGGERS)
                and any(trigger in text for trigger in _QUESTION_TRIGGERS))

    @staticmethod
    def _parse_model_json(raw: str | None) -> dict:
        """兼容空响应、Markdown 代码围栏和 JSON 前后说明文字。"""
        text = (raw or "").strip()
        if not text:
            raise ValueError("模型返回空内容")
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            if start < 0 or end <= start:
                raise
            data = json.loads(text[start:end + 1])
        if not isinstance(data, dict):
            raise ValueError("模型响应不是 JSON 对象")
        return data

    @staticmethod
    def _contains_customer_visible_leak(text: str) -> bool:
        return any(pattern.search(text) for pattern in _CUSTOMER_VISIBLE_FORBIDDEN)

    @staticmethod
    def _clean_legacy_history_reply(text: str) -> str:
        """移除旧历史中的机械重试开场，避免模型继续模仿。"""
        cleaned = _LEGACY_RETRY_PREFIX.sub("", text).strip()
        return cleaned

    @classmethod
    def _validate_customer_reply(cls, text: str) -> str:
        """客户侧禁止出现身份、技术过程和内部交接术语。"""
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("客户回复为空")
        if cls._contains_customer_visible_leak(cleaned):
            raise ValueError("客户回复包含内部身份或处理过程")
        return cleaned

    @classmethod
    def _reply_from_data(cls, msg: StandardMessage, data: dict) -> StandardReply:
        """回复正文严格必填；标签越界时局部降级，不能牵连用户可见回复。"""
        reply_text = str(data.get("reply") or "").strip()
        if not reply_text:
            raise ValueError("JSON 中 reply 为空")
        reply_text = cls._validate_customer_reply(reply_text)

        def choice(name: str):
            allowed, default = _META_CHOICES[name]
            value = data.get(name)
            return value if value in allowed else default

        try:
            confidence = float(data.get("confidence"))
            confidence = max(0.0, min(1.0, confidence))
        except (TypeError, ValueError):
            confidence = None

        summary = data.get("summary")
        return StandardReply(
            session_id=msg.session_id,
            content=reply_text[:4000],
            need_human=data.get("need_human") is True,
            meta=ReplyMeta(
                intent=choice("intent"),
                confidence=confidence,
                is_fallback=data.get("is_fallback") is True,
                summary=str(summary)[:1000] if summary else None,
                emotion_risk=choice("emotion_risk"),
                purchase_intent=choice("purchase_intent"),
                personality=choice("personality"),
                communication_pref=choice("communication_pref"),
                product_focus=choice("product_focus"),
                price_sensitivity=choice("price_sensitivity"),
                decision_stage=choice("decision_stage"),
                service_pref=choice("service_pref"),
                sentiment=choice("sentiment"),
            ),
        )

    def _get_history(self, session_id: str) -> List[dict]:
        """获取指定会话的最近 N 轮历史消息（供多轮上下文）。"""
        dq = self._history.get(session_id)
        if dq:
            return list(dq)
        return []

    def _history_for_message(self, msg: StandardMessage) -> List[dict]:
        """优先使用持久化历史，并按条数和Token预算保留最近内容。"""
        if msg.conversation_history is not None:
            source = [turn.model_dump() for turn in msg.conversation_history]
        else:
            source = self._get_history(msg.session_id)
        selected: list[dict] = []
        tokens = 0
        for turn in reversed(source[-_MAX_HISTORY_TURNS:]):
            turn = dict(turn)
            if turn.get("role") == "assistant":
                turn["content"] = self._clean_legacy_history_reply(turn.get("content", ""))
                if (not turn["content"] or self._contains_customer_visible_leak(turn["content"])):
                    continue
            turn_tokens = self._estimate_tokens(turn.get("content", "")) + 8
            if selected and tokens + turn_tokens > _MAX_HISTORY_TOKENS:
                break
            selected.append(turn)
            tokens += turn_tokens
        return list(reversed(selected))

    def _append_history(self, session_id: str, user_text: str, reply_text: str) -> None:
        """把本轮 user+assistant 消息追加到会话历史。"""
        dq = self._history.get(session_id)
        if dq is None:
            dq = deque(maxlen=_MAX_HISTORY_TURNS)
            self._history[session_id] = dq
        dq.append({"role": "user", "content": user_text})
        dq.append({"role": "assistant", "content": reply_text})

    async def handle(self, msg: StandardMessage) -> StandardReply:
        # 只要有任一模型配了 API Key 就走 LLM 路径
        has_key = any(m.get("api_key") for m in MODEL_REGISTRY.values())
        if has_key:
            return await self._llm_based(msg)
        reply = self._rule_based(msg)
        if msg.conversation_history is None:
            self._append_history(msg.session_id, msg.content, reply.content)
        return reply

    @staticmethod
    def _can_auto_transfer(cfg: dict) -> bool:
        handoff = cfg.get("handoff", {}) or {}
        return bool(handoff.get("enabled") and handoff.get("auto_transfer"))

    @staticmethod
    def _handoff_requested(text: str, cfg: dict) -> bool:
        handoff = cfg.get("handoff", {}) or {}
        return any(keyword and keyword in text for keyword in handoff.get("trigger_keywords", []))

    def _ensure_followup_action(
        self, msg: StandardMessage, reply: StandardReply, cfg: dict
    ) -> StandardReply:
        """话术承诺查询/升级时必须有真实人工动作，避免只安抚不处理。"""
        frustrated = any(word in msg.content for word in _FRUSTRATION_TRIGGERS)
        promised_followup = any(phrase in reply.content for phrase in _FOLLOWUP_PHRASES)
        should_transfer = (frustrated or self._handoff_requested(msg.content, cfg)
                           or (promised_followup and self._can_auto_transfer(cfg)))
        if should_transfer:
            reply.need_human = True
        if frustrated:
            reply.meta.intent = "投诉"
            reply.meta.emotion_risk = "不满"
        return reply

    def _rule_based(self, msg: StandardMessage, cfg: Optional[dict] = None) -> StandardReply:
        """离线桩：靠关键词给出回复与标签，验证主干贯通。"""
        cfg = cfg or load_config()
        text = msg.content
        if "退货" in text or "退款" in text:
            return StandardReply(
                session_id=msg.session_id, content="退货我帮您转给售后同事登记，请稍等。",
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
        if any(word in text for word in ("想买", "选漆", "推荐")):
            return StandardReply(
                session_id=msg.session_id,
                content="可以的。请问主要用在木器、家具还是工艺品？再告诉我期望的颜色和用量，我帮您进一步确认合适的漆。",
                meta=ReplyMeta(intent="其他", confidence=0.65, is_fallback=True,
                               summary="需要补充用途后推荐产品"))
        if any(word in text.lower() for word in ("你好", "hello", "hi")):
            return StandardReply(
                session_id=msg.session_id, content="您好，我在的。您想了解产品、用途、价格还是施工方法？",
                meta=ReplyMeta(intent="其他", confidence=0.7, is_fallback=True))

        frustrated = any(word in text for word in _FRUSTRATION_TRIGGERS)
        factual_question = self._should_lookup_facts(text)
        explicit_handoff = self._handoff_requested(text, cfg)
        should_transfer = (frustrated or explicit_handoff
                           or (factual_question and self._can_auto_transfer(cfg)))
        if should_transfer:
            content = ("这边没处理好，我帮您转给负责人接着跟进，请稍等。"
                       if frustrated else
                       "这个我得再确认一下，我帮您转给熟悉这块的同事接着处理，请稍等。")
        else:
            content = ("我明白您的意思了。您把需要确认的产品或环节告诉我，我直接按重点说明。"
                       if frustrated else
                       "这个我得再确认一下。您把具体产品名称或使用场景发我，我帮您查清楚。")
        return StandardReply(
            session_id=msg.session_id, content=content,
            need_human=should_transfer,
            meta=ReplyMeta(intent="投诉" if frustrated else "其他", confidence=0.3,
                           is_fallback=True, summary="需要查询或人工继续处理",
                           emotion_risk="不满" if frustrated else "正常"))

    async def _repair_plain_reply(self, client, model: str, messages: list[dict]) -> str:
        """内部无感补答：顾客看不到失败尝试，按首次答复直接输出。"""
        repair_messages = [dict(message) for message in messages]
        repair_messages[0] = dict(repair_messages[0])
        repair_messages[0]["content"] += (
            "\n\n== 内部无感补答 ==\n"
            "顾客尚未看到任何答复。把这次当作第一次回复，直接回答当前问题。"
            "不要道歉，不要提刚才、上次、回复是否完整、重试、AI、模型或系统。"
            "需要交接时只说转给相关同事接着处理。此次只输出顾客会看到的中文正文，不要输出 JSON。"
        )
        resp = await client.chat.completions.create(
            model=model, temperature=0.2, messages=repair_messages, max_tokens=400)
        text = (resp.choices[0].message.content or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()[1:]
            if lines and lines[-1].strip() == "```":
                lines.pop()
            text = "\n".join(lines).strip()
        if text.startswith("{"):
            try:
                text = str(self._parse_model_json(text).get("reply") or "").strip()
            except (ValueError, json.JSONDecodeError):
                pass
        text = text.strip().strip('"')
        if not text or text in {"{}", "null"}:
            raise ValueError("直接回答修复仍为空")
        return self._validate_customer_reply(text[:4000])

    async def _llm_based(self, msg: StandardMessage) -> StandardReply:
        """真实 LLM 首答：只返回顾客正文、交接判断和核心分类。
        完整总结与客户画像由 enrich_metadata 在回复发送后异步生成。
        模型降级：主模型失败 → 按 MODEL_REGISTRY fallback 链自动切换。
        健壮性：每个模型 timeout=15s，不可用响应直接切换下一个模型。
        搜索增强：启用 web_search 且用户明确要求联网时，才调用 Exa。"""
        cfg = load_config()
        primary_model = (cfg.get("agent", {}) or {}).get("model") or _DEFAULT_MODEL
        temperature = (cfg.get("agent", {}) or {}).get("temperature", 0.3)
        web_search_enabled = (cfg.get("agent", {}) or {}).get("web_search_enabled", False)

        system_prompt, knowledge_found = self._build_system_prompt(cfg, msg.content)

        # 明确要求联网，或本地知识缺失且属于官网事实问题时，定向查询官网。
        should_search = (self._should_web_search(msg.content)
                         or (not knowledge_found and self._should_lookup_facts(msg.content)))
        if web_search_enabled and should_search:
            search_query = msg.content
            if not self._should_web_search(msg.content):
                search_query = f"site:longtouguoqi.com.cn {msg.content}"
            search_result = await self._web_search(search_query)
            if search_result:
                system_prompt += f"\n\n== 联网搜索结果（仅供参考）==\n{search_result}"
            else:
                system_prompt += ("\n\n当前没有检索到可信资料。不要猜测；如无法准确回答，"
                                  "请说明需要进一步核实，并将 need_human 设为 true。")

        # 拼接历史上下文（多轮对话）
        history = self._history_for_message(msg)
        messages = [
            {"role": "system", "content": system_prompt +
             "\n\n只输出一个简洁 JSON 对象，不要输出解释或额外字段："
             "reply(给顾客的完整回复正文，必填且非空)；"
             "need_human(bool，投诉、退换退款、强烈不满或无法准确处理时为true)；"
             "intent(只能从[咨询价格,投诉,售后,物流,其他]中选一个)；"
             "emotion_risk(只能从[正常,不满,需预警]中选一个)；"
             "confidence(0-1)。"
             "不要在首答中分析客户画像、性格、购买意愿或输出会话总结。"},
        ]
        # 注入客户画像（从飞书拉取的历史画像快照，供 LLM 个性化回复）
        if msg.customer_profile:
            profile = msg.customer_profile
            profile_text = "、".join(f"{k}: {v}" for k, v in profile.items() if v)
            if profile_text:
                messages[0]["content"] += f"\n\n== 客户画像（历史标签，请据此调整回复风格）==\n{profile_text}"
        messages.extend(history)
        messages.append({"role": "user", "content": msg.content})

        # 构建降级链并逐个尝试
        model_chain = self._build_model_chain(primary_model)
        for fallback_model in (_DEFAULT_MODEL, "deepseek-v4-flash", "hy3"):
            if fallback_model not in model_chain:
                model_chain.append(fallback_model)
        last_err = None
        repair_attempted = False
        for model in model_chain:
            model_info = MODEL_REGISTRY.get(model, {})
            api_key = model_info.get("api_key", "")
            base_url = model_info.get("base_url", "")
            if not api_key:
                logger.warning("模型 %s 无 API Key，跳过", model)
                continue

            client = self._get_client(api_key, base_url)
            started = asyncio.get_running_loop().time()
            try:
                raw: str | None = None
                data: dict = {}
                resp = await client.chat.completions.create(
                    model=model,
                    temperature=temperature,
                    messages=messages,
                    response_format={"type": "json_object"},
                    max_tokens=500,
                )
                try:
                    choice_result = resp.choices[0]
                    raw = choice_result.message.content
                    data = self._parse_model_json(raw)
                    reply = self._reply_from_data(msg, data)
                except (ValueError, json.JSONDecodeError) as exc:
                    last_err = exc
                    if not repair_attempted:
                        repair_attempted = True
                        try:
                            repaired_text = await self._repair_plain_reply(client, model, messages)
                            repair_data = dict(data)
                            repair_data["reply"] = repaired_text
                            repair_data["is_fallback"] = True
                            reply = self._reply_from_data(msg, repair_data)
                            reply = self._ensure_followup_action(msg, reply, cfg)
                            logger.warning("模型 %s 的空回复已通过直接回答模式修复", model)
                        except Exception as repair_exc:
                            last_err = repair_exc
                            logger.warning("模型 %s 直接回答修复失败: %s", model, repair_exc)
                        else:
                            if msg.conversation_history is None:
                                self._append_history(msg.session_id, msg.content, reply.content)
                            return reply
                    logger.warning(
                        "模型 %s 响应不可用，继续降级: finish=%s content_len=%d err=%s",
                        model, getattr(resp.choices[0], "finish_reason", None),
                        len(raw or ""), exc,
                    )
                    continue

                if model != primary_model:
                    logger.info("主模型 %s 失败，已降级到 %s", primary_model, model)

                latency_ms = int((asyncio.get_running_loop().time() - started) * 1000)
                logger.info("LLM 调用成功: model=%s latency_ms=%d", model, latency_ms)
                reply = self._ensure_followup_action(msg, reply, cfg)
                if msg.conversation_history is None:
                    self._append_history(msg.session_id, msg.content, reply.content)
                return reply
            except Exception as e:
                last_err = e
                logger.warning("模型 %s 调用失败: %s", model, e)
                continue

        logger.error("所有模型均失败，走兜底: %s", last_err)
        reply = self._rule_based(msg, cfg)
        reply.meta.is_fallback = True
        reply.meta.summary = reply.meta.summary or "已按问题类型查询、澄清或升级人工"
        if msg.conversation_history is None:
            self._append_history(msg.session_id, msg.content, reply.content)
        return reply

    @classmethod
    def _merge_enriched_metadata(cls, base: ReplyMeta, data: dict) -> ReplyMeta:
        """只合并内部画像字段，不允许后台分析改写首答正文或交接判断。"""
        values = base.model_dump()
        summary = str(data.get("summary") or "").strip()
        if summary:
            values["summary"] = summary[:1000]
        for name in (
            "purchase_intent", "personality", "communication_pref",
            "product_focus", "price_sensitivity", "decision_stage",
            "service_pref", "sentiment",
        ):
            allowed, _ = _META_CHOICES[name]
            value = data.get(name)
            if value in allowed:
                values[name] = value
        return ReplyMeta(**values)

    async def enrich_metadata(
        self, msg: StandardMessage, reply: StandardReply
    ) -> ReplyMeta:
        """回复发送成功后生成总结和画像；失败只影响画像，不影响顾客会话。"""
        cfg = load_config()
        primary_model = (cfg.get("agent", {}) or {}).get("model") or _DEFAULT_MODEL
        history = self._history_for_message(msg)[-6:]
        transcript = "\n".join(
            f"{'顾客' if turn.get('role') == 'user' else '客服'}：{turn.get('content', '')}"
            for turn in history
        )
        if transcript:
            transcript += "\n"
        transcript += f"顾客：{msg.content}\n客服：{reply.content}"
        profile_text = json.dumps(msg.customer_profile or {}, ensure_ascii=False)
        messages = [{
            "role": "system",
            "content": (
                "你是客服运营分析员，只分析已经发生的对话，不向顾客说话。"
                "严格输出 JSON，不要输出解释。字段："
                "summary(一句话客观总结)；"
                "purchase_intent([高,中,低,无])；"
                "personality([急躁型,温和型,犹豫型,理性型])；"
                "communication_pref([简洁,详细,友好,专业])；"
                "product_focus([价格,质量,功能,服务,其他])；"
                "price_sensitivity([高,中,低])；"
                "decision_stage([认知,考虑,对比,决策,复购])；"
                "service_pref([自助,人工,混合])；"
                "sentiment([积极,中性,消极])。"
                "证据不足的字段填 null，不得猜测。"
            ),
        }, {
            "role": "user",
            "content": f"历史画像：{profile_text}\n本次对话：\n{transcript}",
        }]

        model_chain = self._build_model_chain(primary_model)
        for fallback_model in (_DEFAULT_MODEL, "deepseek-v4-flash", "hy3"):
            if fallback_model not in model_chain:
                model_chain.append(fallback_model)
        last_error: Exception | None = None
        for model in model_chain:
            model_info = MODEL_REGISTRY.get(model, {})
            api_key = model_info.get("api_key", "")
            base_url = model_info.get("base_url", "")
            if not api_key:
                continue
            try:
                client = self._get_client(api_key, base_url)
                response = await client.chat.completions.create(
                    model=model,
                    temperature=0,
                    messages=messages,
                    response_format={"type": "json_object"},
                    max_tokens=400,
                )
                data = self._parse_model_json(response.choices[0].message.content)
                return self._merge_enriched_metadata(reply.meta, data)
            except Exception as exc:
                last_error = exc
                logger.warning("异步画像分析失败，尝试下一模型: model=%s err=%s", model, exc)
        if last_error:
            logger.error("异步画像分析全部失败，保留首答元数据: %s", last_error)
        return reply.meta.model_copy(deep=True)

    async def set_model(self, model_id: str) -> None:
        pass  # 模型通过管理页配置切换，此方法保留兼容接口

    async def list_available_models(self) -> List[ModelInfo]:
        return [ModelInfo(model_id=mid, display_name=info["display_name"], provider="self-hosted")
                for mid, info in MODEL_REGISTRY.items()]