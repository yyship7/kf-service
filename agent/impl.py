"""agent.impl — 自建智能体实现（唯一允许 import LLM SDK 的文件，RULE-6）。

知识库策略：
  1) 文本类(.md/.txt)按关键词局部检索（非全量塞入），取最相关片段拼进 prompt。
  2) 上传类文件(.pdf/.docx 等)存 knowledge/ 目录，agent 可按文件名引用。
  3) 启用 web_search_enabled 时，知识库无答案 → agent-reach Exa 搜索互联网 → 结果拼进上下文。

打标策略：一次 LLM 调用同时产出回复与标签，解析进 StandardReply.meta。

动态配置：模型/温度/system prompt/额外人设/关联人工策略/搜索开关从 admin_config.json 读取，
    每次 handle 时重新加载，改完即时生效、无需重启。
LLM key 缺失时走规则桩(_rule_based)可离线跑通主干。

健壮性：
    - AsyncOpenAI 客户端在 __init__ 中创建一次并复用（不每次 handle 重建）。
    - LLM 调用设 timeout=15s，失败或空响应自动切换备用模型。
    - JSON 兼容代码围栏与前后说明；标签越界局部降级，不丢弃有效回复。
    - 维护最近 N 轮会话上下文，拼进 messages 提升多轮体验。
    - 仅在用户明确要求联网时调用 agent-reach，搜索失败静默降级。
"""
from __future__ import annotations

import os
import json
import asyncio
import subprocess
import shutil
from pathlib import Path
from typing import List, Dict, Deque, Optional
from collections import deque

from core.models import StandardMessage, StandardReply, ReplyMeta, MsgType, ModelInfo
from admin.config_store import load_config
from core.logger import get_logger

logger = get_logger(__name__)

_PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "system.txt"
_KNOWLEDGE_DIR = Path(__file__).parent.parent / "knowledge"

# 会话上下文：每个 session_id 维护最近 N 轮对话
_MAX_HISTORY_TURNS = 6           # 最近 3 轮（user+assistant 各一条 = 6 条）
_MAX_KNOWLEDGE_TOKENS = 6000     # 知识库 token 上限（粗估：1 中文字 ≈ 2 token）
_MAX_SEARCH_RESULTS = 3          # Exa 搜索最多取 3 条结果拼入
_SEARCH_TIMEOUT = 8              # 联网搜索仅用于明确实时查询，超时快速降级
_DEFAULT_MODEL = "deepseek-chat"
_WEB_SEARCH_TRIGGERS = (
    "联网", "上网", "搜索", "网上查", "查一下最新", "帮我查最新",
    "查官网", "查新闻", "查天气",
)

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
        self._client = None
        self._last_api_key = ""
        self._last_base_url = ""
        self._history: Dict[str, Deque[dict]] = {}

    def _get_client(self, api_key: str, base_url: str):
        """创建或复用 AsyncOpenAI 客户端。api_key/base_url 变化时自动重建。"""
        if self._client is None or self._last_api_key != api_key or self._last_base_url != base_url:
            from openai import AsyncOpenAI
            self._client = AsyncOpenAI(
                api_key=api_key, base_url=base_url, timeout=15.0)
            self._last_api_key = api_key
            self._last_base_url = base_url
            logger.info("LLM 客户端已（重新）创建: base_url=%s", base_url)
        return self._client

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

    def _build_system_prompt(self, cfg: dict, user_query: str) -> str:
        """动态构建 system prompt：
        基础人设(配置或文件) + 自定义人设追加 + 局部知识检索 + 转人工策略。"""
        base = self._get_system_prompt(cfg)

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

        # 转人工策略
        ho = cfg.get("handoff", {}) or {}
        if ho.get("enabled") and ho.get("contact_value"):
            kws = "、".join(ho.get("trigger_keywords", []))
            base += (f"\n\n== 转人工策略 ==\n"
                     f"当用户涉及以下情况时（{kws}），或你无法准确回答时，"
                     f"need_human 置为 true，并在回复中引导用户联系人工："
                     f"{ho.get('contact_type')}：{ho.get('contact_value')}。")
        return base

    def _retrieve_knowledge(self, query: str) -> List[str]:
        """局部知识检索：遍历 .md/.txt 文件，按关键词匹配取相关段落。
        简单实现：把每个文件按段落分，匹配查询中的关键词，取命中的段落。
        未来可替换为向量检索。"""
        if not _KNOWLEDGE_DIR.exists():
            return []
        snippets: List[str] = []
        # 提取查询关键词（简单分词）
        keywords = [w for w in query.replace("，", " ").replace("。", " ").split() if len(w) >= 2]
        if not keywords:
            # 无关键词时取每个文件前 500 字作为概览
            for f in sorted(_KNOWLEDGE_DIR.glob("*.md")):
                text = f.read_text(encoding="utf-8", errors="ignore")[:500]
                snippets.append(f"# {f.stem}\n{text}")
            for f in sorted(_KNOWLEDGE_DIR.glob("*.txt")):
                text = f.read_text(encoding="utf-8", errors="ignore")[:500]
                snippets.append(f"# {f.stem}\n{text}")
            return snippets

        for f in sorted(_KNOWLEDGE_DIR.glob("*")):
            if f.suffix.lower() not in (".md", ".txt") or not f.is_file():
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            # 按空行分段
            paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
            for para in paragraphs:
                # 命中任一关键词即取该段
                if any(kw in para for kw in keywords):
                    snippet = f"# {f.stem}\n{para[:800]}"
                    snippets.append(snippet)
                    if len(snippets) >= 10:  # 最多 10 段
                        break
            if len(snippets) >= 10:
                break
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
                mcporter, "call", f"exa.web_search_exa(query: \"{query}\", numResults: {_MAX_SEARCH_RESULTS})",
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
    def _reply_from_data(msg: StandardMessage, data: dict) -> StandardReply:
        """回复正文严格必填；标签越界时局部降级，不能牵连用户可见回复。"""
        reply_text = str(data.get("reply") or "").strip()
        if not reply_text:
            raise ValueError("JSON 中 reply 为空")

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
        model/temperature/prompt 每次动态读配置。
        模型降级：主模型失败 → 按 MODEL_REGISTRY fallback 链自动切换。
        健壮性：每个模型 timeout=15s，不可用响应直接切换下一个模型。
        搜索增强：启用 web_search 且用户明确要求联网时，才调用 Exa。"""
        cfg = load_config()
        primary_model = (cfg.get("agent", {}) or {}).get("model") or _DEFAULT_MODEL
        temperature = (cfg.get("agent", {}) or {}).get("temperature", 0.3)
        web_search_enabled = (cfg.get("agent", {}) or {}).get("web_search_enabled", False)

        system_prompt = self._build_system_prompt(cfg, msg.content)

        # 如果启用了联网搜索，尝试搜索补充上下文
        if web_search_enabled and self._should_web_search(msg.content):
            search_result = await self._web_search(msg.content)
            if search_result:
                system_prompt += f"\n\n== 联网搜索结果（仅供参考）==\n{search_result}"

        # 拼接历史上下文（多轮对话）
        history = self._get_history(msg.session_id)
        messages = [
            {"role": "system", "content": system_prompt +
             "\n\n严格输出 JSON，字段与取值约束："
             "reply(给用户的回复文本)；"
             "intent(意图，只能从[咨询价格,投诉,售后,物流,其他]中选一个)；"
             "confidence(0-1)；"
             "need_human(bool，投诉/退货/无法处理等敏感诉求为true)；"
             "is_fallback(bool，是否走了兜底)；"
             "summary(一句话会话总结)；"
             "emotion_risk(情绪风险，只能从[正常,不满,需预警]中选一个)；"
             "purchase_intent(购买意愿，只能从[高,中,低,无]中选一个)；"
             "personality(性格倾向，只能从[急躁型,温和型,犹豫型,理性型]中选一个)；"
             "communication_pref(沟通偏好，只能从[简洁,详细,友好,专业]中选一个)；"
             "product_focus(产品关注点，只能从[价格,质量,功能,服务,其他]中选一个)；"
             "price_sensitivity(价格敏感度，只能从[高,中,低]中选一个)；"
             "decision_stage(决策阶段，只能从[认知,考虑,对比,决策,复购]中选一个)；"
             "service_pref(服务偏好，只能从[自助,人工,混合]中选一个)；"
             "sentiment(情感倾向，只能从[积极,中性,消极]中选一个)"},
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
                resp = await client.chat.completions.create(
                    model=model,
                    temperature=temperature,
                    messages=messages,
                    response_format={"type": "json_object"},
                    max_tokens=800,
                )
                try:
                    choice_result = resp.choices[0]
                    raw = choice_result.message.content
                    data = self._parse_model_json(raw)
                    reply = self._reply_from_data(msg, data)
                except (ValueError, json.JSONDecodeError) as exc:
                    last_err = exc
                    logger.warning(
                        "模型 %s 响应不可用，继续降级: finish=%s content_len=%d err=%s",
                        model, getattr(resp.choices[0], "finish_reason", None),
                        len(raw or ""), exc,
                    )
                    continue

                self._append_history(msg.session_id, msg.content, reply.content)

                if model != primary_model:
                    logger.info("主模型 %s 失败，已降级到 %s", primary_model, model)

                latency_ms = int((asyncio.get_running_loop().time() - started) * 1000)
                logger.info("LLM 调用成功: model=%s latency_ms=%d", model, latency_ms)
                return reply
            except Exception as e:
                last_err = e
                logger.warning("模型 %s 调用失败: %s", model, e)
                continue

        logger.error("所有模型均失败，走兜底: %s", last_err)
        reply = self._rule_based(msg)
        reply.meta.is_fallback = True
        reply.meta.summary = "LLM 不可用，已使用本地规则回复"
        return reply

    @staticmethod
    def _fallback_reply(msg: StandardMessage, text: str) -> StandardReply:
        """兜底回复：LLM 不可用时给用户的友好提示。"""
        return StandardReply(
            session_id=msg.session_id, content=text,
            meta=ReplyMeta(intent="其他", confidence=0.0, is_fallback=True,
                           summary="LLM 不可用，走兜底回复", emotion_risk="正常"))

    async def set_model(self, model_id: str) -> None:
        pass  # 模型通过管理页配置切换，此方法保留兼容接口

    async def list_available_models(self) -> List[ModelInfo]:
        return [ModelInfo(model_id=mid, display_name=info["display_name"], provider="self-hosted")
                for mid, info in MODEL_REGISTRY.items()]