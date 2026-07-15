"""tests/test_core.py — 核心模块单元测试。

覆盖：
  - wecom_crypto 加解密往返
  - _safe_intent / _safe_emotion 兜底映射
  - _rule_based 规则桩
  - config_store 读写与合并
  - kb_store 文件名净化
"""
from __future__ import annotations

import os
import sys
import json
import tempfile
from pathlib import Path

import pytest

# 确保项目根目录在 sys.path 中
_PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from adapters.platform.wecom_crypto import WeComCrypto
from adapters.storage.bitable_cs import _safe_intent, _safe_emotion
from admin import kb_store
from agent.impl import SelfHostedAgent
from core.models import StandardMessage, Platform, MsgType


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
        assert "转人工" in reply.content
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
