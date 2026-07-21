from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from admin.api import AgentCfg, CampaignSendReq, TaskCreateReq
from app_factory import build_app_context, reset_app_context
from core.message_service import ReliableMessageService
from core.models import Platform, ReplyMeta, StandardMessage, StandardReply
from core.platform_interface import SendResult


class FakeAgent:
    def __init__(self):
        self.received_history = []

    async def handle(self, msg):
        self.received_history.append(list(msg.conversation_history or []))
        return StandardReply(session_id=msg.session_id, content="收到", meta=ReplyMeta(intent="其他"))


class FakeStorage:
    def __init__(self):
        self.saved = []

    async def save_qa(self, msg, reply):
        self.saved.append(msg.msg_id)
        return True


class FakeAdapter:
    def __init__(self, failures=0):
        self.failures = failures
        self.calls = 0
        self.cursor_commits = 0

    async def send(self, reply):
        self.calls += 1
        if self.calls <= self.failures:
            return SendResult(ok=False, latency_ms=1, error="temporary")
        return SendResult(ok=True, latency_ms=1)

    def commit_cursor(self):
        self.cursor_commits += 1

    async def fetch_new_messages(self, callback_token):
        return [make_msg(msg_id=f"callback-{callback_token}")]


def make_msg(msg_id="m1", session_id="s1"):
    return StandardMessage(
        msg_id=msg_id,
        session_id=session_id,
        user_id=session_id,
        platform=Platform.MOCK,
        content="你好",
        timestamp=1700000000000,
    )


def row_status(db_path: Path, msg_id: str):
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT status, attempts FROM inbox WHERE msg_id=?", (msg_id,)).fetchone()


def test_persistent_idempotency_and_send_retry(tmp_path):
    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter(failures=2)
        storage = FakeStorage()
        service = ReliableMessageService(FakeAgent(), storage, {"official_kf": adapter}, db_path)

        assert service.enqueue([make_msg()], "official_kf") == 1
        assert service.enqueue([make_msg()], "official_kf") == 0
        assert adapter.cursor_commits == 2

        row = service._claim_ready(1)[0]
        await service._process_row(row)
        assert adapter.calls == 3
        await asyncio.gather(*service._managed_tasks)
        assert storage.saved == ["m1"]
        assert row_status(db_path, "m1")[0] == "done"
    asyncio.run(run())


def test_slow_post_processing_does_not_block_user_reply(tmp_path):
    class SlowStorage(FakeStorage):
        async def save_qa(self, msg, reply):
            await asyncio.sleep(0.2)
            await super().save_qa(msg, reply)

    async def run():
        db_path = tmp_path / "queue.db"
        storage = SlowStorage()
        service = ReliableMessageService(FakeAgent(), storage, {"official_kf": FakeAdapter()}, db_path)
        service.enqueue([make_msg()], "official_kf")
        row = service._claim_ready(1)[0]

        started = time.perf_counter()
        await service._process_row(row)
        elapsed = time.perf_counter() - started

        assert elapsed < 0.1
        assert row_status(db_path, "m1")[0] == "done"
        assert storage.saved == []
        await asyncio.gather(*service._managed_tasks)
        assert storage.saved == ["m1"]

    asyncio.run(run())


def test_conversation_history_survives_service_restart(tmp_path):
    async def run():
        db_path = tmp_path / "queue.db"
        first_agent = FakeAgent()
        first = ReliableMessageService(first_agent, FakeStorage(), {"official_kf": FakeAdapter()}, db_path)
        first.enqueue([make_msg(msg_id="m1", session_id="customer-1")], "official_kf")
        await first._process_row(first._claim_ready(1)[0])
        assert first_agent.received_history == [[]]

        second_agent = FakeAgent()
        second = ReliableMessageService(second_agent, FakeStorage(), {"official_kf": FakeAdapter()}, db_path)
        second.enqueue([make_msg(msg_id="m2", session_id="customer-1")], "official_kf")
        await second._process_row(second._claim_ready(1)[0])

        assert [(turn.role, turn.content) for turn in second_agent.received_history[0]] == [
            ("user", "你好"),
            ("assistant", "收到"),
        ]
        history = second._load_history("official_kf", "customer-1")
        assert [(turn.role, turn.content) for turn in history] == [
            ("user", "你好"), ("assistant", "收到"),
            ("user", "你好"), ("assistant", "收到"),
        ]

    asyncio.run(run())


def test_conversation_history_is_isolated_by_platform(tmp_path):
    db_path = tmp_path / "queue.db"
    service = ReliableMessageService(
        FakeAgent(), FakeStorage(),
        {"official_kf": FakeAdapter(), "wecom_kf": FakeAdapter()}, db_path,
    )
    msg = make_msg(msg_id="same-id", session_id="same-user")
    reply = StandardReply(session_id="same-user", content="公众号回复")
    service._save_history("official_kf", msg, reply)

    assert len(service._load_history("official_kf", "same-user")) == 2
    assert service._load_history("wecom_kf", "same-user") == []


def test_failed_send_returns_message_to_queue(tmp_path):
    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter(failures=99)
        service = ReliableMessageService(FakeAgent(), FakeStorage(), {"official_kf": adapter}, db_path)
        service.enqueue([make_msg()], "official_kf")

        row = service._claim_ready(1)[0]
        await service._process_row(row)
        status, attempts = row_status(db_path, "m1")
        assert status == "pending"
        assert attempts == 1
    asyncio.run(run())


def test_callback_event_is_persisted_and_consumed(tmp_path):
    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter()
        service = ReliableMessageService(FakeAgent(), FakeStorage(), {"official_kf": adapter}, db_path)
        event_id = service.enqueue_callback("official_kf", "token")
        assert event_id > 0
        row = service._claim_callbacks(1)[0]
        await service._process_callback(row)
        assert row_status(db_path, "callback-token")[0] == "pending"
    asyncio.run(run())


def test_strict_request_validation():
    with pytest.raises(ValidationError):
        AgentCfg(model="unknown")
    with pytest.raises(ValidationError):
        AgentCfg(temperature=3)
    with pytest.raises(ValidationError):
        CampaignSendReq(content="x", user_ids=["u"], interval_sec=0)
    with pytest.raises(ValidationError):
        TaskCreateReq(name="x", mode="bad", content="x", schedule={})


def test_reply_meta_validation():
    with pytest.raises(ValidationError):
        ReplyMeta(intent="未知")
    with pytest.raises(ValidationError):
        ReplyMeta(confidence=1.5)


def test_app_context_is_reused(monkeypatch):
    reset_app_context()
    monkeypatch.delenv("WECOM_KF_SECRET", raising=False)
    monkeypatch.delenv("WX_SHOP_APPID", raising=False)
    first = build_app_context()
    second = build_app_context()
    assert first is second
    reset_app_context()


def test_incomplete_optional_channel_credentials_are_not_enabled(monkeypatch):
    reset_app_context()
    monkeypatch.setenv("WECOM_KF_SECRET", "stale-secret")
    monkeypatch.setenv("WECOM_KF_OPEN_KFID", "stale-kfid")
    monkeypatch.setenv("WECOM_KF_CALLBACK_TOKEN", "stale-token")
    monkeypatch.setenv("WECOM_KF_CALLBACK_AESKEY", "not-a-43-character-key")
    monkeypatch.setenv("WX_SHOP_APPID", "stale-appid")
    monkeypatch.setenv("WX_SHOP_APPSECRET", "stale-secret")
    monkeypatch.setenv("WX_SHOP_CALLBACK_TOKEN", "stale-token")
    monkeypatch.setenv("WX_SHOP_CALLBACK_AESKEY", "not-a-43-character-key")

    context = build_app_context()

    assert set(context["adapters"]) == {"official_kf"}
    reset_app_context()


def test_history_write_failure_does_not_resend_delivered_reply(tmp_path, monkeypatch):
    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter()
        service = ReliableMessageService(FakeAgent(), FakeStorage(), {"official_kf": adapter}, db_path)
        service.enqueue([make_msg()], "official_kf")
        monkeypatch.setattr(service, "_save_history", lambda *_: (_ for _ in ()).throw(RuntimeError("disk full")))

        await service._process_row(service._claim_ready(1)[0])

        assert adapter.calls == 1
        assert row_status(db_path, "m1")[0] == "done"

    asyncio.run(run())