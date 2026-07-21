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
        self.sent_contents = []
        self.cursor_commits = 0

    async def send(self, reply):
        self.calls += 1
        self.sent_contents.append(reply.content)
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


def test_slow_post_processing_does_not_block_user_reply(tmp_path, monkeypatch):
    class SlowStorage(FakeStorage):
        async def save_qa(self, msg, reply):
            await asyncio.sleep(0.2)
            await super().save_qa(msg, reply)

    async def run():
        db_path = tmp_path / "queue.db"
        storage = SlowStorage()
        service = ReliableMessageService(FakeAgent(), storage, {"official_kf": FakeAdapter()}, db_path)
        monkeypatch.setattr(service, "_message_coalesce_seconds", lambda: 0)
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


def test_session_messages_are_coalesced_before_reply(tmp_path, monkeypatch):
    class EchoAgent(FakeAgent):
        async def handle(self, msg):
            self.received_history.append(list(msg.conversation_history or []))
            return StandardReply(session_id=msg.session_id, content=f"已理解：{msg.content}")

    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter()
        agent = EchoAgent()
        service = ReliableMessageService(agent, FakeStorage(), {"official_kf": adapter}, db_path)
        monkeypatch.setattr(service, "_message_coalesce_seconds", lambda: 0)
        first = make_msg("m1", "customer-1")
        second = make_msg("m2", "customer-1")
        first.content = "想买木器漆"
        second.content = "用于儿童家具"
        service.enqueue([first, second], "official_kf")

        await service._process_row(service._claim_ready(1)[0])

        assert adapter.sent_contents == ["已理解：想买木器漆\n用于儿童家具"]
        assert [(turn.role, turn.content) for turn in service._load_history("official_kf", "customer-1")] == [
            ("user", "想买木器漆\n用于儿童家具"),
            ("assistant", "已理解：想买木器漆\n用于儿童家具"),
        ]
        with sqlite3.connect(db_path) as conn:
            statuses = conn.execute("SELECT status FROM inbox ORDER BY msg_id").fetchall()
        assert statuses == [("done",), ("done",)]
        await asyncio.gather(*service._managed_tasks)

    asyncio.run(run())


def test_reply_can_be_sent_in_natural_paragraphs(tmp_path, monkeypatch):
    async def run():
        adapter = FakeAdapter()
        service = ReliableMessageService(FakeAgent(), FakeStorage(), {"official_kf": adapter}, tmp_path / "queue.db")
        monkeypatch.setattr("admin.config_store.load_config", lambda: {"agent": {
            "reply_delivery_mode": "split", "reply_split_interval_seconds": 0,
        }})

        await service._send_reply(
            "official_kf", adapter,
            StandardReply(session_id="s1", content="第一段\n\n第二段\n第三段"),
        )

        assert adapter.sent_contents == ["第一段", "第二段", "第三段"]

    asyncio.run(run())


def test_coalesced_batch_failure_releases_every_message(tmp_path, monkeypatch):
    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter(failures=99)
        service = ReliableMessageService(
            FakeAgent(), FakeStorage(), {"official_kf": adapter}, db_path
        )
        monkeypatch.setattr(service, "_message_coalesce_seconds", lambda: 0)
        service.enqueue(
            [make_msg("m1", "customer-1"), make_msg("m2", "customer-1")],
            "official_kf",
        )

        await service._process_row(service._claim_ready(1)[0])

        with sqlite3.connect(db_path) as conn:
            states = conn.execute(
                "SELECT status, attempts FROM inbox ORDER BY msg_id"
            ).fetchall()
        assert states == [("pending", 1), ("pending", 1)]

    asyncio.run(run())


def test_split_delivery_resumes_without_repeating_sent_parts(tmp_path, monkeypatch):
    class ParagraphAgent(FakeAgent):
        async def handle(self, msg):
            return StandardReply(session_id=msg.session_id, content="第一段\n第二段")

    class PartialAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.fail_second = True
            self.successful_contents = []

        async def send(self, reply):
            self.calls += 1
            if reply.content == "第二段" and self.fail_second:
                return SendResult(ok=False, latency_ms=1, error="temporary")
            self.successful_contents.append(reply.content)
            return SendResult(ok=True, latency_ms=1)

    class NoCallAgent(FakeAgent):
        async def handle(self, msg):
            raise AssertionError("恢复分条投递时不应重新调用 Agent")

    async def run():
        db_path = tmp_path / "queue.db"
        adapter = PartialAdapter()
        monkeypatch.setattr("admin.config_store.load_config", lambda: {"agent": {
            "reply_delivery_mode": "split", "reply_split_interval_seconds": 0,
        }})
        first = ReliableMessageService(
            ParagraphAgent(), FakeStorage(), {"official_kf": adapter}, db_path
        )
        monkeypatch.setattr(first, "_message_coalesce_seconds", lambda: 0)
        first.enqueue([make_msg()], "official_kf")

        await first._process_row(first._claim_ready(1)[0])
        assert adapter.successful_contents == ["第一段"]
        assert row_status(db_path, "m1") == ("pending", 1)

        adapter.fail_second = False
        restarted = ReliableMessageService(
            NoCallAgent(), FakeStorage(), {"official_kf": adapter}, db_path
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE inbox SET available_at=0 WHERE msg_id='m1'")
        await restarted._process_row(restarted._claim_ready(1)[0])

        assert adapter.successful_contents == ["第一段", "第二段"]
        assert row_status(db_path, "m1")[0] == "done"
        assert [(turn.role, turn.content) for turn in restarted._load_history("official_kf", "s1")] == [
            ("user", "你好"), ("assistant", "第一段\n第二段"),
        ]
        await asyncio.gather(*restarted._managed_tasks)

    asyncio.run(run())


def test_excessive_new_messages_remain_for_next_reply(tmp_path, monkeypatch):
    class StreamingAgent(FakeAgent):
        def __init__(self):
            super().__init__()
            self.calls = 0
            self.service = None

        async def handle(self, msg):
            self.calls += 1
            followup = make_msg(f"m{self.calls + 1}", "customer-1")
            followup.content = f"补充{self.calls + 1}"
            followup.timestamp += self.calls
            self.service.enqueue([followup], "official_kf")
            return StandardReply(
                session_id=msg.session_id, content=f"回答：{msg.content}"
            )

    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter()
        agent = StreamingAgent()
        service = ReliableMessageService(
            agent, FakeStorage(), {"official_kf": adapter}, db_path
        )
        agent.service = service
        monkeypatch.setattr(service, "_message_coalesce_seconds", lambda: 0)
        first = make_msg("m1", "customer-1")
        first.content = "问题1"
        service.enqueue([first], "official_kf")

        await service._process_row(service._claim_ready(1)[0])

        assert agent.calls == 3
        assert adapter.sent_contents == ["回答：问题1\n补充2\n补充3"]
        with sqlite3.connect(db_path) as conn:
            states = conn.execute(
                "SELECT msg_id, status FROM inbox ORDER BY msg_id"
            ).fetchall()
        assert states == [
            ("m1", "done"), ("m2", "done"), ("m3", "done"), ("m4", "pending"),
        ]
        await asyncio.gather(*service._managed_tasks)

    asyncio.run(run())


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
        AgentCfg(message_coalesce_seconds=10.1)
    with pytest.raises(ValidationError):
        AgentCfg(reply_delivery_mode="paragraphs")
    with pytest.raises(ValidationError):
        AgentCfg(reply_split_interval_seconds=-0.1)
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


def test_completion_write_failure_does_not_resend_delivered_reply(tmp_path, monkeypatch):
    async def run():
        db_path = tmp_path / "queue.db"
        adapter = FakeAdapter()
        service = ReliableMessageService(
            FakeAgent(), FakeStorage(), {"official_kf": adapter}, db_path
        )
        monkeypatch.setattr(service, "_message_coalesce_seconds", lambda: 0)
        service.enqueue([make_msg()], "official_kf")
        complete_delivery = service._complete_delivery
        failures = 1

        def fail_once(delivery):
            nonlocal failures
            if failures:
                failures -= 1
                raise sqlite3.OperationalError("database temporarily unavailable")
            return complete_delivery(delivery)

        monkeypatch.setattr(service, "_complete_delivery", fail_once)
        await service._process_row(service._claim_ready(1)[0])

        assert adapter.calls == 1
        assert row_status(db_path, "m1") == ("pending", 1)
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE inbox SET available_at=0 WHERE msg_id='m1'")
        await service._process_row(service._claim_ready(1)[0])

        assert adapter.calls == 1
        assert row_status(db_path, "m1")[0] == "done"
        await asyncio.gather(*service._managed_tasks)

    asyncio.run(run())