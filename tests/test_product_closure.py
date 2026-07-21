from __future__ import annotations

import asyncio
import io
import sqlite3
import time
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from adapters.storage.bitable_cs import BitableCSStorage
from admin import api as admin_api
from admin import kb_store
from admin.api import CampaignSendReq, HumanReplyReq
from core.message_service import ReliableMessageService
from core.models import Platform, ReplyMeta, StandardMessage, StandardReply
from core.operations_store import OperationsStore, make_customer_key
from core.platform_interface import SendResult


def make_message(
    msg_id: str,
    adapter_name: str = "official_kf",
    user_id: str = "same-user",
) -> StandardMessage:
    platform = {
        "official_kf": Platform.OFFICIAL_KF,
        "wecom_kf": Platform.WECOM_KF,
        "wx_shop_kf": Platform.WX_SHOP_KF,
    }.get(adapter_name, Platform.MOCK)
    return StandardMessage(
        msg_id=msg_id,
        session_id=user_id,
        user_id=user_id,
        platform=platform,
        content="我要咨询售后",
        timestamp=int(time.time() * 1000),
    )


def make_reply(need_human: bool = False, fallback: bool = False) -> StandardReply:
    return StandardReply(
        session_id="same-user",
        content="我帮您转给售后同事接着处理。" if need_human else "已经为您查到答案。",
        need_human=need_human,
        meta=ReplyMeta(
            intent="售后" if need_human else "其他",
            emotion_risk="不满" if need_human else "正常",
            is_fallback=fallback,
        ),
    )


def docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("退换货申请会由售后同事继续处理")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "时效"
    table.rows[0].cells[1].text = "48小时"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def xlsx_bytes() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "商品知识"
    sheet.append(["商品", "发货时效"])
    sheet.append(["木器漆", "48小时"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


def pdf_bytes() -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 72 720 Td (Shipping within 48 hours) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "name,builder,needle",
    [
        ("售后.docx", docx_bytes, "售后同事"),
        ("商品.xlsx", xlsx_bytes, "木器漆"),
        ("物流.csv", lambda: "地区,时效\n广东,次日达\n".encode(), "次日达"),
        ("shipping.pdf", pdf_bytes, "48 hours"),
    ],
)
def test_multiformat_knowledge_is_extracted_and_searchable(
    tmp_path, monkeypatch, name, builder, needle
):
    monkeypatch.setattr(kb_store, "_KB_DIR", tmp_path / "knowledge")

    result = kb_store.save_upload(name, builder())
    files = {item["name"]: item for item in kb_store.list_files()}
    documents = dict(kb_store.iter_search_documents())

    assert result["indexed"] is True
    assert result["extracted_chars"] > 0
    assert files[name]["extraction_status"] == "ready"
    assert files[name]["editable"] is False
    assert needle in documents[Path(name).stem]


def test_failed_knowledge_extraction_does_not_save_source(tmp_path, monkeypatch):
    knowledge_dir = tmp_path / "knowledge"
    monkeypatch.setattr(kb_store, "_KB_DIR", knowledge_dir)

    with pytest.raises(kb_store.KnowledgeExtractionError, match="JSON 解析失败"):
        kb_store.save_upload("broken.json", b"{not-json")

    assert not (knowledge_dir / "broken.json").exists()
    assert kb_store.list_files() == []


def test_operations_metrics_and_handoff_lifecycle(tmp_path):
    store = OperationsStore(tmp_path / "operations.db")
    official_msg = make_message("same-message", "official_kf")
    wecom_msg = make_message("same-message", "wecom_kf")

    assert store.record_interaction(official_msg, make_reply(), "official_kf", 120)
    assert store.record_interaction(wecom_msg, make_reply(True), "wecom_kf", 280)
    assert not store.record_interaction(wecom_msg, make_reply(True), "wecom_kf", 280)

    metrics = store.overview_metrics()
    assert metrics["today_questions"] == 2
    assert metrics["today_active_customers"] == 2
    assert metrics["contained_count"] == 1
    assert metrics["escalated_count"] == 1
    assert metrics["containment_rate"] == 50
    assert metrics["avg_response_ms"] == 200

    case_id = store.open_handoff_case(wecom_msg, make_reply(True), "wecom_kf")
    assert store.open_handoff_case(wecom_msg, make_reply(True), "wecom_kf") == case_id
    with sqlite3.connect(store.db_path) as connection:
        connection.execute(
            "UPDATE handoff_cases SET created_at=? WHERE case_id=?",
            (int((time.time() - 120) * 1000), case_id),
        )

    pending = store.list_cases("pending", overdue_minutes=1)
    assert len(pending) == 1
    assert pending[0]["overdue"] is True
    assert pending[0]["customer_key"] == make_customer_key("wecom_kf", "same-user")

    assigned = store.claim_case(case_id, "小杨", overdue_minutes=1)
    assert assigned["status"] == "assigned"
    assert assigned["assignee"] == "小杨"
    assert assigned["accepted_at"]

    resolved = store.resolve_case(case_id, "小杨", "退款已确认")
    assert resolved["status"] == "resolved"
    assert resolved["resolution_note"] == "退款已确认"
    assert store.claim_case(case_id, "其他同事") is None
    assert store.resolve_case(case_id, "其他同事") is None

    final_metrics = store.overview_metrics(overdue_minutes=1)
    assert final_metrics["open_cases"] == 0
    assert final_metrics["resolved_cases"] == 1
    assert final_metrics["overdue_cases"] == 0


class QueueAgent:
    async def handle(self, msg):
        return StandardReply(
            session_id=msg.session_id,
            content="收到",
            meta=ReplyMeta(intent="其他", emotion_risk="正常"),
        )


class QueueAdapter:
    def __init__(self):
        self.send_calls = 0
        self.cursor_commits = 0

    async def send(self, reply):
        self.send_calls += 1
        return SendResult(ok=True, latency_ms=1)

    def commit_cursor(self):
        self.cursor_commits += 1


class QueueStorage:
    def __init__(self):
        self.saved = []
        self.remembered = []

    async def save_qa(self, msg, reply, adapter_name="official_kf"):
        self.saved.append((adapter_name, msg.msg_id))
        return "record-id"

    def remember_customer_profile(self, customer_key, reply):
        self.remembered.append(customer_key)


def test_same_message_id_is_accepted_once_per_channel(tmp_path):
    database = tmp_path / "queue.db"
    service = ReliableMessageService(
        QueueAgent(),
        QueueStorage(),
        {"official_kf": QueueAdapter(), "wecom_kf": QueueAdapter()},
        database,
    )

    assert service.enqueue([make_message("duplicate", "official_kf")], "official_kf") == 1
    assert service.enqueue([make_message("duplicate", "wecom_kf")], "wecom_kf") == 1
    assert service.enqueue([make_message("duplicate", "official_kf")], "official_kf") == 0

    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT adapter_name, msg_id FROM inbox ORDER BY adapter_name"
        ).fetchall()
    assert rows == [("official_kf", "duplicate"), ("wecom_kf", "duplicate")]


def test_legacy_inbox_schema_migrates_without_losing_messages(tmp_path):
    database = tmp_path / "legacy-inbox.db"
    legacy_message = make_message("shared-id", "official_kf")
    now = time.time()
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE inbox (
                msg_id TEXT PRIMARY KEY,
                adapter_name TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                available_at REAL NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_error TEXT
            )"""
        )
        connection.execute(
            """INSERT INTO inbox
               (msg_id, adapter_name, payload, status, attempts,
                available_at, created_at, updated_at, last_error)
               VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, NULL)""",
            (
                legacy_message.msg_id,
                "official_kf",
                legacy_message.model_dump_json(),
                now,
                now,
                now,
            ),
        )

    service = ReliableMessageService(
        QueueAgent(),
        QueueStorage(),
        {"official_kf": QueueAdapter(), "wecom_kf": QueueAdapter()},
        database,
    )

    assert service.enqueue(
        [make_message("shared-id", "wecom_kf")], "wecom_kf"
    ) == 1
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            """SELECT adapter_name, msg_id, payload
               FROM inbox ORDER BY adapter_name"""
        ).fetchall()
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(inbox)")
        }
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='inbox'"
        ).fetchone()[0]

    assert [(row[0], row[1]) for row in rows] == [
        ("official_kf", "shared-id"),
        ("wecom_kf", "shared-id"),
    ]
    assert StandardMessage.model_validate_json(rows[0][2]) == legacy_message
    assert "id" in columns
    assert "UNIQUE(adapter_name, msg_id)" in table_sql


def test_legacy_history_schema_migrates_to_channel_scoped_identity(tmp_path):
    database = tmp_path / "legacy-history.db"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE conversation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                msg_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                adapter_name TEXT NOT NULL DEFAULT '',
                UNIQUE(msg_id, role)
            )"""
        )
        connection.executemany(
            """INSERT INTO conversation_history
               (session_id, msg_id, role, content, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            [
                ("legacy-session", "shared-id", "user", "历史问题", 1.0),
                ("legacy-session", "shared-id", "assistant", "历史回复", 2.0),
            ],
        )

    service = ReliableMessageService(
        QueueAgent(), QueueStorage(), {"wecom_kf": QueueAdapter()}, database
    )
    message = make_message("shared-id", "wecom_kf", user_id="legacy-session")
    service._save_history("wecom_kf", message, make_reply())

    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            """SELECT adapter_name, msg_id, role, content
               FROM conversation_history ORDER BY adapter_name, role"""
        ).fetchall()
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='conversation_history'"
        ).fetchone()[0]

    assert len(rows) == 4
    assert {row[0] for row in rows} == {"official_kf", "wecom_kf"}
    assert "UNIQUE(adapter_name, msg_id, role)" in table_sql


def test_metadata_failure_never_requeues_delivered_reply(tmp_path):
    class FailingMetadataAgent(QueueAgent):
        async def enrich_metadata(self, msg, reply):
            raise RuntimeError("metadata unavailable")

    async def run():
        database = tmp_path / "queue.db"
        adapter = QueueAdapter()
        storage = QueueStorage()
        service = ReliableMessageService(
            FailingMetadataAgent(), storage, {"official_kf": adapter}, database
        )
        service.enqueue([make_message("metadata-fail")], "official_kf")
        await service._process_row(service._claim_ready(1)[0])
        await asyncio.gather(*list(service._managed_tasks))

        with sqlite3.connect(database) as connection:
            status = connection.execute(
                "SELECT status FROM inbox WHERE adapter_name=? AND msg_id=?",
                ("official_kf", "metadata-fail"),
            ).fetchone()[0]
        assert status == "done"
        assert adapter.send_calls == 1
        assert storage.saved == [("official_kf", "metadata-fail")]

    asyncio.run(run())


class DirectAdapter:
    def __init__(self, label):
        self.label = label
        self.sent = []

    async def send_text(self, user_id, content):
        self.sent.append((user_id, content))
        return True

    async def get_customer_info(self, user_id):
        return {"nickname": f"{self.label}-{user_id}"}


class RouteStorage:
    def __init__(self):
        self.human = []
        self.campaign = []
        self.resolved = []

    async def save_human_reply(self, user_id, content, *args, **kwargs):
        self.human.append((kwargs.get("adapter_name"), user_id, content, kwargs.get("assignee")))
        return True

    async def resolve_pending_records(self, customer_key, assignee, note):
        self.resolved.append((customer_key, assignee, note))
        return 1

    async def save_campaign_message(self, user_id, content, *args, **kwargs):
        self.campaign.append((kwargs.get("adapter_name"), user_id, content))
        return True


def test_post_process_case_update_failures_do_not_block_storage(tmp_path, monkeypatch):
    from admin import config_store

    class CustomerAdapter(QueueAdapter):
        async def get_customer_info(self, user_id):
            return {"nickname": "测试顾客"}

    class FailingCaseOperations:
        def __init__(self):
            self.delivery_attempts = 0
            self.customer_attempts = 0

        def open_handoff_case(self, msg, reply, adapter_name):
            return "case-id"

        def update_case_delivery(self, case_id, **kwargs):
            self.delivery_attempts += 1
            raise sqlite3.OperationalError("case delivery unavailable")

        def update_case_customer(self, case_id, customer_name):
            self.customer_attempts += 1
            raise sqlite3.OperationalError("case customer unavailable")

    storage = QueueStorage()
    adapter = CustomerAdapter()
    service = ReliableMessageService(
        QueueAgent(), storage, {"official_kf": adapter}, tmp_path / "post.db"
    )
    operations = FailingCaseOperations()
    service.operations = operations
    monkeypatch.setattr(
        config_store,
        "load_config",
        lambda: {"handoff": {}, "upgrade": {"enabled": False}},
    )

    asyncio.run(
        service._post_process(
            make_message("post-process"),
            make_reply(True),
            adapter,
            "official_kf",
        )
    )

    assert operations.delivery_attempts == 2
    assert operations.customer_attempts == 1
    assert storage.saved == [("official_kf", "post-process")]
    assert storage.remembered == ["official_kf:same-user"]


def test_human_reply_and_campaign_route_to_original_channel(tmp_path, monkeypatch):
    import app_factory

    official = DirectAdapter("official")
    wecom = DirectAdapter("wecom")
    storage = RouteStorage()
    operations = OperationsStore(tmp_path / "routes.db")
    context = {
        "adapter": official,
        "adapters": {"official_kf": official, "wecom_kf": wecom},
        "storage": storage,
    }
    monkeypatch.setattr(app_factory, "build_app_context", lambda: context)
    monkeypatch.setattr(admin_api, "_check", lambda _: None)
    monkeypatch.setattr(admin_api, "_operations", operations)

    official_case = operations.open_handoff_case(
        make_message("official-case", "official_kf"), make_reply(True), "official_kf"
    )
    wecom_case = operations.open_handoff_case(
        make_message("wecom-case", "wecom_kf"), make_reply(True), "wecom_kf"
    )

    async def run():
        response = await admin_api.human_reply(
            HumanReplyReq(
                customer_key="wecom_kf:same-user",
                content="售后已经为您处理好了。",
                assignee="小杨",
            ),
            x_admin_token="test",
        )
        assert response["platform"] == "wecom_kf"
        assert response["resolved_cases"] == 1
        assert official.sent == []
        assert wecom.sent == [("same-user", "售后已经为您处理好了。")]

        official_result = await admin_api._campaign_send_impl(
            CampaignSendReq(
                content="公众号活动通知",
                user_ids=["official_kf:same-user"],
                interval_sec=1,
                dedup_hours=0,
            )
        )
        wecom_result = await admin_api._campaign_send_impl(
            CampaignSendReq(
                content="企微活动通知",
                user_ids=["wecom_kf:same-user"],
                interval_sec=1,
                dedup_hours=0,
            )
        )
        assert official_result["results"][0]["platform"] == "official_kf"
        assert wecom_result["results"][0]["platform"] == "wecom_kf"

    asyncio.run(run())

    assert operations.get_case(wecom_case)["status"] == "resolved"
    assert operations.get_case(official_case)["status"] == "pending"
    assert official.sent == [("same-user", "公众号活动通知")]
    assert wecom.sent[-1] == ("same-user", "企微活动通知")
    assert {row[0] for row in storage.campaign} == {"official_kf", "wecom_kf"}


def test_human_reply_reports_post_send_failures_without_resending(
    tmp_path, monkeypatch
):
    import app_factory

    class FailingStorage:
        async def save_human_reply(self, *args, **kwargs):
            raise RuntimeError("feishu write unavailable")

        async def resolve_pending_records(self, *args, **kwargs):
            raise RuntimeError("feishu update unavailable")

    class FailingOperations:
        def resolve_customer_cases(self, *args, **kwargs):
            raise sqlite3.OperationalError("operations unavailable")

    adapter = DirectAdapter("wecom")
    context = {
        "adapter": adapter,
        "adapters": {"wecom_kf": adapter},
        "storage": FailingStorage(),
    }
    monkeypatch.setattr(app_factory, "build_app_context", lambda: context)
    monkeypatch.setattr(admin_api, "_check", lambda _: None)
    monkeypatch.setattr(admin_api, "_operations", FailingOperations())

    response = asyncio.run(
        admin_api.human_reply(
            HumanReplyReq(
                customer_key="wecom_kf:same-user",
                content="已经为您处理好了。",
                assignee="小杨",
            ),
            x_admin_token="test",
        )
    )

    assert response["ok"] is True
    assert adapter.sent == [("same-user", "已经为您处理好了。")] 
    assert set(response["warnings"]) == {
        "飞书回复留痕未同步",
        "本地工单状态未同步",
        "飞书待处理状态未同步",
    }


def test_operational_field_check_is_locked_and_retries_after_failure(monkeypatch):
    class Response:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    class FlakyHttp:
        def __init__(self):
            self.get_calls = 0

        async def get(self, *args, **kwargs):
            self.get_calls += 1
            if self.get_calls == 1:
                raise RuntimeError("temporary network failure")
            return Response(
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {"field_name": name}
                            for name in (
                                "平台",
                                "客户标识",
                                "会话ID",
                                "消息ID",
                                "处理人",
                                "接单时间",
                                "关闭时间",
                                "处理结果",
                            )
                        ]
                    },
                }
            )

    storage = BitableCSStorage()
    http = FlakyHttp()

    async def fake_token():
        return "token"

    monkeypatch.setattr(storage, "_get_token", fake_token)
    monkeypatch.setattr(storage, "_get_http", lambda: http)

    async def run():
        await storage._ensure_operational_fields()
        assert storage._schema_checked is False
        assert storage._schema_retry_at > time.monotonic()
        storage._schema_retry_at = 0.0
        await asyncio.gather(
            *(storage._ensure_operational_fields() for _ in range(5))
        )

    asyncio.run(run())

    assert storage._schema_checked is True
    assert http.get_calls == 2


def test_claim_pending_record_only_updates_matching_message(monkeypatch):
    storage = BitableCSStorage()
    rows = [
        {
            "record_id": "r1",
            "customer_key": "wecom_kf:u1",
            "msg_id": "m1",
            "status": "待处理",
            "accepted_at": None,
        },
        {
            "record_id": "r2",
            "customer_key": "wecom_kf:u1",
            "msg_id": "m2",
            "status": "待处理",
            "accepted_at": None,
        },
    ]
    updates = []

    async def fake_list_records(**kwargs):
        return rows

    async def fake_update(record_id, fields, context=""):
        updates.append((record_id, fields, context))
        return True

    monkeypatch.setattr(storage, "list_records", fake_list_records)
    monkeypatch.setattr(storage, "_update_record", fake_update)

    count = asyncio.run(storage.claim_pending_records("wecom_kf:u1", "小杨", "m2"))

    assert count == 1
    assert updates[0][0] == "r2"
    assert updates[0][1]["处理人"] == "小杨"
    assert "是否已处理" not in updates[0][1]


def test_health_reports_each_enabled_channel(monkeypatch):
    import agent.impl as agent_impl
    import webhook_kf

    class HealthyStorage:
        async def check_health(self):
            return True

    class HealthAdapter:
        def __init__(self, fail=False):
            self.fail = fail

        async def get_access_token(self):
            if self.fail:
                raise RuntimeError("channel unavailable")
            return "token"

    registry = {
        "deepseek-chat": {"api_key": "key"},
        "deepseek-v4-flash": {"api_key": ""},
        "hy3": {"api_key": ""},
    }
    monkeypatch.setattr(agent_impl, "MODEL_REGISTRY", registry)
    monkeypatch.setattr(
        webhook_kf, "load_config", lambda: {"agent": {"model": "deepseek-chat"}}
    )
    monkeypatch.setattr(webhook_kf, "_storage", HealthyStorage())
    monkeypatch.setattr(
        webhook_kf,
        "_adapters",
        {
            "official_kf": HealthAdapter(),
            "wecom_kf": HealthAdapter(fail=True),
            "wx_shop_kf": HealthAdapter(),
        },
    )

    result = asyncio.run(webhook_kf.health())

    assert result["channels"]["official_account"]["status"] == "not_configured"
    assert result["channels"]["official_kf"]["status"] == "ok"
    assert result["channels"]["official_kf"]["label"] == "企业微信客服"
    assert result["channels"]["wecom_kf"]["status"] == "error"
    assert result["channels"]["wx_shop_kf"]["status"] == "ok"
    assert result["wechat"] == "error"
    assert result["status"] == "degraded"


def test_unconfigured_channels_do_not_degrade_health(monkeypatch):
    import agent.impl as agent_impl
    import webhook_kf

    class HealthyStorage:
        async def check_health(self):
            return True

    class HealthAdapter:
        async def get_access_token(self):
            return "token"

    monkeypatch.setattr(
        agent_impl,
        "MODEL_REGISTRY",
        {
            "deepseek-chat": {"api_key": "key"},
            "deepseek-v4-flash": {"api_key": ""},
            "hy3": {"api_key": ""},
        },
    )
    monkeypatch.setattr(
        webhook_kf, "load_config", lambda: {"agent": {"model": "deepseek-chat"}}
    )
    monkeypatch.setattr(webhook_kf, "_storage", HealthyStorage())
    monkeypatch.setattr(webhook_kf, "_adapters", {"official_kf": HealthAdapter()})

    result = asyncio.run(webhook_kf.health())

    assert result["status"] == "ok"
    assert result["wechat"] == "ok"
    assert result["channels"]["official_kf"]["status"] == "ok"
    assert result["channels"]["official_account"]["status"] == "not_configured"
    assert result["channels"]["wx_shop_kf"]["status"] == "not_configured"