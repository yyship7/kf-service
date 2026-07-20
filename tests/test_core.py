"""tests/test_core.py — 核心模块单元测试。

覆盖：
  - wecom_crypto 加解密往返
  - _safe_intent / _safe_emotion 兜底映射
  - _rule_based 规则桩
  - config_store 读写与合并
  - kb_store 文件名净化
"""
from __future__ import annotations

import asyncio
import os
import sys
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

# 确保项目根目录在 sys.path 中
_PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from adapters.platform.wecom_crypto import WeComCrypto
from adapters.storage.bitable_cs import _safe_intent, _safe_emotion
from admin import kb_store
from agent import impl as agent_impl
from agent.impl import SelfHostedAgent
from core.models import ConversationTurn, StandardMessage, Platform, MsgType


# ============ wecom_crypto 加解密往返 ============

class TestWeComCrypto:
    """企业微信加解密模块测试。"""

    def _make_crypto(self):
        """构造一个测试用 WeComCrypto 实例。"""
        # 使用固定的 token / aes_key / corp_id
        token = "QDG6eT"
        # 43 位 EncodingAESKey（base64 解出 32 字节）
        aes_key = "jWmYm7qr5nMoAUwZRjGtBxmz3KA1tkAj3ykkR6q2B2C"
        corp_id = "wx5823bf96d3bd56c7"
        return WeComCrypto(token=token, aes_key=aes_key, corp_id=corp_id)

    def test_sign_consistency(self):
        """同一参数多次签名结果一致。"""
        crypto = self._make_crypto()
        s1 = crypto._sign("1409654289", "1372623149", "test_encrypt")
        s2 = crypto._sign("1409654289", "1372623149", "test_encrypt")
        assert s1 == s2

    def test_check_signature_correct(self):
        """正确签名通过校验。"""
        crypto = self._make_crypto()
        ts, nonce, enc = "1409654289", "1372623149", "test_encrypt"
        sig = crypto._sign(ts, nonce, enc)
        assert crypto.check_signature(sig, ts, nonce, enc)

    def test_check_signature_wrong(self):
        """错误签名不通过校验。"""
        crypto = self._make_crypto()
        assert not crypto.check_signature("wrong_sig", "ts", "nonce", "enc")


# ============ _safe_intent / _safe_emotion 兜底映射 ============

class TestSafeMapping:
    """飞书单选字段兜底映射测试。"""

    @pytest.mark.parametrize("val,expected", [
        ("咨询价格", "咨询价格"),
        ("投诉", "投诉"),
        ("售后", "售后"),
        ("物流", "物流"),
        ("其他", "其他"),
        (None, "其他"),
        ("无效值", "其他"),
        ("", "其他"),
    ])
    def test_safe_intent(self, val, expected):
        assert _safe_intent(val) == expected

    @pytest.mark.parametrize("val,expected", [
        ("正常", "正常"),
        ("不满", "不满"),
        ("需预警", "需预警"),
        (None, "正常"),
        ("无效值", "正常"),
        ("", "正常"),
    ])
    def test_safe_emotion(self, val, expected):
        assert _safe_emotion(val) == expected


# ============ _rule_based 规则桩 ============

class TestRuleBased:
    """离线规则桩测试。"""

    def _make_msg(self, content: str) -> StandardMessage:
        return StandardMessage(
            msg_id="test-1", session_id="s1", user_id="u1",
            platform=Platform.MOCK, msg_type=MsgType.TEXT,
            content=content, timestamp=1700000000000)

    def test_refund(self):
        agent = SelfHostedAgent()
        reply = agent._rule_based(self._make_msg("我要退货"))
        assert "售后同事" in reply.content
        assert "人工客服" not in reply.content
        assert reply.need_human is True
        assert reply.meta.intent == "售后"

    def test_shipping(self):
        agent = SelfHostedAgent()
        reply = agent._rule_based(self._make_msg("什么时候发货"))
        assert "48" in reply.content
        assert reply.meta.intent == "物流"

    def test_stock(self):
        agent = SelfHostedAgent()
        reply = agent._rule_based(self._make_msg("有货吗"))
        assert "有货" in reply.content

    def test_fallback(self):
        agent = SelfHostedAgent()
        reply = agent._rule_based(self._make_msg("你好啊"))
        assert reply.meta.is_fallback is True

    def test_unknown_fact_is_escalated_with_friendly_message(self):
        agent = SelfHostedAgent()
        reply = agent._rule_based(self._make_msg("你们有哪些漆？"), {
            "handoff": {"enabled": True, "auto_transfer": True, "trigger_keywords": []}
        })
        assert reply.need_human is True
        assert "再确认" in reply.content
        assert "同事接着处理" in reply.content
        assert "人工" not in reply.content
        assert "系统暂时无法处理" not in reply.content

    def test_frustrated_user_is_naturally_acknowledged_and_escalated(self):
        agent = SelfHostedAgent()
        reply = agent._rule_based(self._make_msg("听不懂？"), {
            "handoff": {"enabled": True, "auto_transfer": True, "trigger_keywords": []}
        })
        assert reply.need_human is True
        assert "没处理好" in reply.content
        assert "负责人" in reply.content
        assert "回复不完整" not in reply.content
        assert reply.meta.intent == "投诉"
        assert reply.meta.emotion_risk == "不满"


class TestAgentRobustOutput:
    """模型输出解析失败不能直接向用户发送系统错误。"""

    def _make_msg(self) -> StandardMessage:
        return StandardMessage(
            msg_id="llm-1", session_id="s1", user_id="u1",
            platform=Platform.MOCK, msg_type=MsgType.TEXT,
            content="你好", timestamp=1700000000000,
        )

    def test_empty_model_output_is_rejected_for_fallback_chain(self):
        with pytest.raises(ValueError, match="空内容"):
            SelfHostedAgent._parse_model_json("")

    def test_markdown_json_is_supported(self):
        data = SelfHostedAgent._parse_model_json(
            '```json\n{"reply":"您好","intent":"其他"}\n```'
        )
        assert data["reply"] == "您好"

    def test_invalid_metadata_does_not_discard_reply(self):
        reply = SelfHostedAgent._reply_from_data(self._make_msg(), {
            "reply": "您好，有什么可以帮您？",
            "intent": "模型自创意图",
            "confidence": 5,
            "emotion_risk": "未知风险",
        })
        assert reply.content == "您好，有什么可以帮您？"
        assert reply.meta.intent == "其他"
        assert reply.meta.confidence == 1.0
        assert reply.meta.emotion_risk == "正常"

    @pytest.mark.parametrize("text", [
        "抱歉，刚才的回复不完整，我重新回答一下。",
        "很抱歉，上次的回答不够完整。",
        "我是一个智能助手，可以继续为您服务。",
        "当前系统繁忙，请稍后再试。",
        "作为AI，我不能确定这个问题。",
        "我帮您转人工客服处理。",
    ])
    def test_customer_visible_internal_language_is_rejected(self, text):
        with pytest.raises(ValueError, match="内部身份或处理过程"):
            SelfHostedAgent._reply_from_data(self._make_msg(), {"reply": text})

    @pytest.mark.parametrize("text", [
        "这款木器漆建议薄涂多遍，每遍干透后再继续。",
        "这款漆可以配合机器人喷涂，先调好黏度。",
        "PAINT系列需要先做小样测试。",
    ])
    def test_normal_customer_language_is_not_blocked(self, text):
        reply = SelfHostedAgent._reply_from_data(self._make_msg(), {"reply": text})
        assert reply.content == text

    def test_legacy_retry_prefix_is_removed_from_history(self):
        agent = SelfHostedAgent()
        msg = self._make_msg()
        msg.conversation_history = [
            ConversationTurn(role="user", content="木器漆怎么刷？"),
            ConversationTurn(
                role="assistant",
                content="抱歉，刚才的回复不完整，木器漆要薄涂多遍。",
            ),
        ]
        assert agent._history_for_message(msg)[-1]["content"] == "木器漆要薄涂多遍。"

    def test_web_search_only_for_explicit_realtime_queries(self):
        assert SelfHostedAgent._should_web_search("你好，请介绍一下产品") is False
        assert SelfHostedAgent._should_web_search("请联网搜索今天的天气") is True

    def test_chinese_question_retrieves_relevant_knowledge(self, monkeypatch, tmp_path):
        knowledge_dir = tmp_path / "knowledge"
        knowledge_dir.mkdir()
        (knowledge_dir / "店铺.md").write_text(
            "## 发货\n付款后48小时内发货。\n\n## 退货\n支持七天退货。", encoding="utf-8"
        )
        monkeypatch.setattr(agent_impl, "_KNOWLEDGE_DIR", knowledge_dir)
        snippets = SelfHostedAgent()._retrieve_knowledge("什么时候发货？")
        assert snippets
        assert "48小时" in snippets[0]

    def test_persisted_history_takes_priority_over_process_memory(self):
        agent = SelfHostedAgent()
        agent._append_history("s1", "旧的内存问题", "旧的内存回答")
        msg = self._make_msg()
        msg.conversation_history = [
            ConversationTurn(role="user", content="持久化问题"),
            ConversationTurn(role="assistant", content="持久化回答"),
        ]
        assert agent._history_for_message(msg) == [
            {"role": "user", "content": "持久化问题"},
            {"role": "assistant", "content": "持久化回答"},
        ]

    def test_empty_structured_reply_is_repaired_before_model_switch(self, monkeypatch):
        calls = []

        class FakeCompletions:
            async def create(self, **kwargs):
                calls.append(kwargs)
                content = ('{"reply":"","intent":"其他"}' if len(calls) == 1
                           else "这个我得再确认一下，我帮您转给相关同事接着处理。")
                return SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=content), finish_reason="stop"
                )])

        client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
        registry = {
            "deepseek-chat": {"api_key": "key", "base_url": "url", "fallback": "deepseek-v4-flash"},
            "deepseek-v4-flash": {"api_key": "key", "base_url": "url", "fallback": "deepseek-chat"},
            "hy3": {"api_key": "", "base_url": "url", "fallback": "deepseek-chat"},
        }
        monkeypatch.setattr(agent_impl, "MODEL_REGISTRY", registry)
        monkeypatch.setattr(agent_impl, "load_config", lambda: {
            "agent": {"model": "deepseek-chat", "temperature": 0.3, "web_search_enabled": False},
            "handoff": {"enabled": True, "auto_transfer": True, "trigger_keywords": []},
        })
        agent = SelfHostedAgent()
        monkeypatch.setattr(agent, "_get_client", lambda *_: client)

        reply = asyncio.run(agent._llm_based(self._make_msg()))

        assert len(calls) == 2
        assert all(call["model"] == "deepseek-chat" for call in calls)
        assert "再确认" in reply.content
        assert "相关同事" in reply.content
        assert "抱歉" not in reply.content
        assert "回复" not in reply.content
        assert reply.need_human is True
        assert reply.meta.is_fallback is True
        repair_messages = calls[1]["messages"]
        assert all(message.get("content") != '{"reply":"","intent":"其他"}'
                   for message in repair_messages)
        assert "顾客尚未看到任何答复" in repair_messages[0]["content"]

    def test_non_json_primary_response_can_be_repaired(self, monkeypatch):
        contents = iter(["这不是JSON", "请使用木器漆，并注意薄涂多遍和通风。"])

        class FakeCompletions:
            async def create(self, **kwargs):
                return SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=next(contents)), finish_reason="stop"
                )])

        client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
        monkeypatch.setattr(agent_impl, "MODEL_REGISTRY", {
            "deepseek-chat": {"api_key": "key", "base_url": "url", "fallback": None},
            "deepseek-v4-flash": {"api_key": "", "base_url": "url", "fallback": None},
            "hy3": {"api_key": "", "base_url": "url", "fallback": None},
        })
        monkeypatch.setattr(agent_impl, "load_config", lambda: {
            "agent": {"model": "deepseek-chat", "temperature": 0.3, "web_search_enabled": False},
            "handoff": {"enabled": True, "auto_transfer": True, "trigger_keywords": []},
        })
        agent = SelfHostedAgent()
        monkeypatch.setattr(agent, "_get_client", lambda *_: client)

        reply = asyncio.run(agent._llm_based(self._make_msg()))

        assert "薄涂多遍" in reply.content
        assert reply.meta.is_fallback is True

    def test_empty_primary_response_falls_back_to_next_model(self, monkeypatch):
        calls = []

        class FakeCompletions:
            async def create(self, **kwargs):
                model = kwargs["model"]
                calls.append(model)
                content = "" if model == "deepseek-v4-flash" else '{"reply":"正常回复","intent":"其他"}'
                return SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=content), finish_reason="stop"
                )])

        client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
        registry = {
            "deepseek-v4-flash": {"api_key": "key", "base_url": "url", "fallback": "deepseek-chat"},
            "deepseek-chat": {"api_key": "key", "base_url": "url", "fallback": "deepseek-v4-flash"},
            "hy3": {"api_key": "", "base_url": "url", "fallback": "deepseek-chat"},
        }
        monkeypatch.setattr(agent_impl, "MODEL_REGISTRY", registry)
        monkeypatch.setattr(agent_impl, "load_config", lambda: {
            "agent": {"model": "deepseek-v4-flash", "temperature": 0.3, "web_search_enabled": False}
        })
        agent = SelfHostedAgent()
        monkeypatch.setattr(agent, "_get_client", lambda *_: client)

        reply = asyncio.run(agent._llm_based(self._make_msg()))

        assert calls == ["deepseek-v4-flash", "deepseek-v4-flash", "deepseek-chat"]
        assert reply.content == "正常回复"
        assert "系统暂时无法处理" not in reply.content


# ============ config_store 读写与合并 ============

class TestConfigStore:
    """配置存储测试。"""

    def test_load_config_has_defaults(self, monkeypatch, tmp_path):
        """首次加载（无文件）应返回含默认值的配置。"""
        from admin import config_store
        monkeypatch.setattr(config_store, "_CONFIG_PATH", tmp_path / "admin_config.json")
        cfg = config_store.load_config()
        assert "agent" in cfg
        assert "handoff" in cfg
        assert "admin_password" in cfg
        # 首次启动应自动生成口令（非空）
        assert cfg["admin_password"]

    def test_save_and_load(self, monkeypatch, tmp_path):
        """保存后加载应读到新值。"""
        from admin import config_store
        config_path = tmp_path / "admin_config.json"
        monkeypatch.setattr(config_store, "_CONFIG_PATH", config_path)
        # 首次加载触发口令生成
        config_store.load_config()
        # 保存自定义配置
        config_store.save_config({"agent": {"model": "test-model"}})
        cfg = config_store.load_config()
        assert cfg["agent"]["model"] == "test-model"
        # 默认字段不应丢
        assert "temperature" in cfg["agent"]

    def test_update_section(self, monkeypatch, tmp_path):
        """更新单节应合并而非覆盖。"""
        from admin import config_store
        config_path = tmp_path / "admin_config.json"
        monkeypatch.setattr(config_store, "_CONFIG_PATH", config_path)
        config_store.load_config()
        config_store.update_section("agent", {"temperature": 0.5})
        cfg = config_store.load_config()
        assert cfg["agent"]["temperature"] == 0.5
        # model 不应丢
        assert "model" in cfg["agent"]


# ============ kb_store 文件名净化 ============

class TestKbStore:
    """知识库文件管理测试。"""

    def test_safe_name_strips_path(self):
        """文件名净化：去掉路径部分。"""
        assert kb_store._safe_name("../../etc/passwd") == "passwd"
        assert kb_store._safe_name("/tmp/evil.md") == "evil.md"

    def test_safe_name_dangerous_chars(self):
        """文件名净化：危险字符替换为下划线。"""
        safe = kb_store._safe_name("file<>|*.md")
        assert "<" not in safe and ">" not in safe and "|" not in safe

    def test_save_and_read(self, tmp_path, monkeypatch):
        """保存并读取知识库文件。"""
        monkeypatch.setattr(kb_store, "_KB_DIR", tmp_path / "kb")
        result = kb_store.save_file("测试知识.md", "这是测试内容")
        assert result["name"] == "测试知识.md"
        content = kb_store.read_file("测试知识.md")
        assert "测试内容" in content

    def test_delete(self, tmp_path, monkeypatch):
        """删除知识库文件。"""
        monkeypatch.setattr(kb_store, "_KB_DIR", tmp_path / "kb")
        kb_store.save_file("to_delete.md", "内容")
        assert kb_store.delete_file("to_delete.md") is True
        assert kb_store.delete_file("to_delete.md") is False  # 已删

    def test_only_md_txt_allowed(self, tmp_path, monkeypatch):
        """只允许 .md/.txt 后缀。"""
        monkeypatch.setattr(kb_store, "_KB_DIR", tmp_path / "kb")
        # save_file 会自动补 .md 后缀
        result = kb_store.save_file("evil.exe", "内容")
        assert result["name"].endswith(".md") or result["name"].endswith(".txt")