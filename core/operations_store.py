"""客服运营账本：统一记录首答指标、渠道身份与交接工单生命周期。"""
from __future__ import annotations

import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from core.models import StandardMessage, StandardReply

_DB_PATH = Path(__file__).parent.parent / ".message_queue.db"

PLATFORM_LABELS = {
    "official_kf": "企业微信客服",
    "wecom_kf": "企业微信客服（附加通道）",
    "wx_shop_kf": "微信小店客服",
    "mock": "测试渠道",
}


def make_customer_key(adapter_name: str, user_id: str) -> str:
    """生成跨渠道唯一客户标识，避免相同平台用户ID互相覆盖。"""
    return f"{adapter_name}:{user_id}"


def split_customer_key(value: str, default_adapter: str = "official_kf") -> tuple[str, str]:
    """解析渠道命名空间标识；兼容历史接口传入的裸 user_id。"""
    adapter_name, separator, user_id = (value or "").partition(":")
    if separator and adapter_name in PLATFORM_LABELS and user_id:
        return adapter_name, user_id
    return default_adapter, value


class OperationsStore:
    """SQLite 运营账本，与可靠消息队列共用数据库文件。"""

    def __init__(self, db_path: Path = _DB_PATH):
        self.db_path = Path(db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS service_interactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    adapter_name TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    customer_key TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    msg_id TEXT NOT NULL,
                    occurred_at INTEGER NOT NULL,
                    reply_sent_at INTEGER NOT NULL,
                    need_human INTEGER NOT NULL DEFAULT 0,
                    intent TEXT,
                    fallback INTEGER NOT NULL DEFAULT 0,
                    response_latency_ms INTEGER,
                    created_at REAL NOT NULL,
                    UNIQUE(adapter_name, msg_id)
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_interactions_day "
                "ON service_interactions(occurred_at, adapter_name)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_interactions_customer "
                "ON service_interactions(customer_key, occurred_at DESC)"
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS handoff_cases (
                    case_id TEXT PRIMARY KEY,
                    adapter_name TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    customer_key TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    msg_id TEXT NOT NULL,
                    customer_name TEXT,
                    question TEXT NOT NULL,
                    ai_reply TEXT NOT NULL,
                    intent TEXT,
                    emotion TEXT,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'assigned', 'resolved')),
                    assignee TEXT,
                    created_at INTEGER NOT NULL,
                    accepted_at INTEGER,
                    resolved_at INTEGER,
                    resolution_note TEXT,
                    transfer_status TEXT NOT NULL DEFAULT 'pending',
                    notification_status TEXT NOT NULL DEFAULT 'pending',
                    updated_at INTEGER NOT NULL,
                    UNIQUE(adapter_name, msg_id)
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_handoff_open "
                "ON handoff_cases(status, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_handoff_customer "
                "ON handoff_cases(customer_key, status, created_at DESC)"
            )

    def record_interaction(
        self,
        msg: StandardMessage,
        reply: StandardReply,
        adapter_name: str,
        response_latency_ms: int | None = None,
    ) -> bool:
        customer_key = make_customer_key(adapter_name, msg.user_id)
        now_ms = int(time.time() * 1000)
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT OR IGNORE INTO service_interactions
                   (adapter_name, platform, customer_key, user_id, session_id, msg_id,
                    occurred_at, reply_sent_at, need_human, intent, fallback,
                    response_latency_ms, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    adapter_name,
                    msg.platform.value,
                    customer_key,
                    msg.user_id,
                    msg.session_id,
                    msg.msg_id,
                    msg.timestamp,
                    now_ms,
                    int(reply.need_human),
                    reply.meta.intent,
                    int(reply.meta.is_fallback),
                    response_latency_ms,
                    time.time(),
                ),
            )
        return cursor.rowcount > 0

    def open_handoff_case(
        self, msg: StandardMessage, reply: StandardReply, adapter_name: str
    ) -> str:
        case_id = uuid.uuid5(
            uuid.NAMESPACE_URL, f"kf-handoff:{adapter_name}:{msg.msg_id}"
        ).hex
        customer_key = make_customer_key(adapter_name, msg.user_id)
        now_ms = int(time.time() * 1000)
        with self._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO handoff_cases
                   (case_id, adapter_name, platform, customer_key, user_id, session_id,
                    msg_id, customer_name, question, ai_reply, intent, emotion,
                    status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    case_id,
                    adapter_name,
                    msg.platform.value,
                    customer_key,
                    msg.user_id,
                    msg.session_id,
                    msg.msg_id,
                    msg.customer_name or "",
                    msg.content,
                    reply.content,
                    reply.meta.intent,
                    reply.meta.emotion_risk,
                    now_ms,
                    now_ms,
                ),
            )
            row = conn.execute(
                "SELECT case_id FROM handoff_cases WHERE adapter_name=? AND msg_id=?",
                (adapter_name, msg.msg_id),
            ).fetchone()
        return row["case_id"] if row else case_id

    def update_case_delivery(
        self,
        case_id: str,
        *,
        transfer_status: str | None = None,
        notification_status: str | None = None,
    ) -> None:
        changes: list[str] = []
        values: list[Any] = []
        if transfer_status is not None:
            changes.append("transfer_status=?")
            values.append(transfer_status)
        if notification_status is not None:
            changes.append("notification_status=?")
            values.append(notification_status)
        if not changes:
            return
        changes.append("updated_at=?")
        values.append(int(time.time() * 1000))
        values.append(case_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE handoff_cases SET {', '.join(changes)} WHERE case_id=?",
                values,
            )

    def update_case_customer(self, case_id: str, customer_name: str) -> None:
        if not customer_name:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE handoff_cases SET customer_name=?, updated_at=? WHERE case_id=?",
                (customer_name, int(time.time() * 1000), case_id),
            )

    @staticmethod
    def _row_to_case(row: sqlite3.Row, overdue_minutes: int = 30) -> dict:
        item = dict(row)
        item["platform_label"] = PLATFORM_LABELS.get(
            item["adapter_name"], item["adapter_name"]
        )
        overdue_before = int((time.time() - overdue_minutes * 60) * 1000)
        item["overdue"] = (
            item["status"] != "resolved" and item["created_at"] < overdue_before
        )
        return item

    def get_case(self, case_id: str, overdue_minutes: int = 30) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM handoff_cases WHERE case_id=?", (case_id,)
            ).fetchone()
        return self._row_to_case(row, overdue_minutes) if row else None

    def list_cases(
        self, status: str = "open", limit: int = 500, overdue_minutes: int = 30
    ) -> list[dict]:
        where = "WHERE status IN ('pending','assigned')" if status == "open" else ""
        params: list[Any] = []
        if status in {"pending", "assigned", "resolved"}:
            where = "WHERE status=?"
            params.append(status)
        params.append(max(1, min(limit, 2000)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM handoff_cases {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_case(row, overdue_minutes) for row in rows]

    def open_cases_by_customer(
        self, overdue_minutes: int = 30
    ) -> dict[str, list[dict]]:
        grouped: dict[str, list[dict]] = {}
        for case in self.list_cases(
            "open", limit=2000, overdue_minutes=overdue_minutes
        ):
            grouped.setdefault(case["customer_key"], []).append(case)
        return grouped

    def claim_case(
        self, case_id: str, assignee: str, overdue_minutes: int = 30
    ) -> dict | None:
        assignee = assignee.strip() or "后台同事"
        now_ms = int(time.time() * 1000)
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE handoff_cases
                   SET status='assigned', assignee=?, accepted_at=COALESCE(accepted_at, ?),
                       updated_at=?
                   WHERE case_id=? AND status IN ('pending','assigned')""",
                (assignee, now_ms, now_ms, case_id),
            )
        if cursor.rowcount == 0:
            return None
        return self.get_case(case_id, overdue_minutes)

    def resolve_case(
        self, case_id: str, assignee: str, note: str = "", overdue_minutes: int = 30
    ) -> dict | None:
        assignee = assignee.strip() or "后台同事"
        now_ms = int(time.time() * 1000)
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE handoff_cases
                   SET status='resolved', assignee=?, accepted_at=COALESCE(accepted_at, ?),
                       resolved_at=?, resolution_note=?, updated_at=?
                   WHERE case_id=? AND status IN ('pending','assigned')""",
                (assignee, now_ms, now_ms, note[:2000], now_ms, case_id),
            )
        if cursor.rowcount == 0:
            return None
        return self.get_case(case_id, overdue_minutes)

    def resolve_customer_cases(
        self, customer_key: str, assignee: str, note: str = ""
    ) -> int:
        assignee = assignee.strip() or "后台同事"
        now_ms = int(time.time() * 1000)
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE handoff_cases
                   SET status='resolved', assignee=?, accepted_at=COALESCE(accepted_at, ?),
                       resolved_at=?, resolution_note=?, updated_at=?
                   WHERE customer_key=? AND status IN ('pending','assigned')""",
                (assignee, now_ms, now_ms, note[:2000], now_ms, customer_key),
            )
        return cursor.rowcount

    def overview_metrics(self, overdue_minutes: int = 30) -> dict:
        now = datetime.now()
        today_start_ms = int(
            now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
        )
        overdue_before = int((time.time() - overdue_minutes * 60) * 1000)
        with self._connect() as conn:
            today = conn.execute(
                """SELECT COUNT(*) AS questions,
                          COUNT(DISTINCT customer_key) AS active_customers,
                          COALESCE(SUM(CASE WHEN need_human=0 THEN 1 ELSE 0 END),0) AS contained,
                          COALESCE(SUM(CASE WHEN need_human=1 THEN 1 ELSE 0 END),0) AS escalated,
                          COALESCE(SUM(CASE WHEN fallback=1 THEN 1 ELSE 0 END),0) AS fallbacks,
                          CAST(AVG(response_latency_ms) AS INTEGER) AS avg_latency_ms
                   FROM service_interactions WHERE occurred_at>=?""",
                (today_start_ms,),
            ).fetchone()
            all_time = conn.execute(
                "SELECT COUNT(*) AS questions, MIN(occurred_at) AS tracking_started_at "
                "FROM service_interactions"
            ).fetchone()
            case_counts = conn.execute(
                """SELECT
                       COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END),0) AS pending,
                       COALESCE(SUM(CASE WHEN status='assigned' THEN 1 ELSE 0 END),0) AS assigned,
                       COALESCE(SUM(CASE WHEN status='resolved' THEN 1 ELSE 0 END),0) AS resolved,
                       COALESCE(SUM(CASE WHEN status!='resolved' AND created_at<? THEN 1 ELSE 0 END),0) AS overdue
                   FROM handoff_cases""",
                (overdue_before,),
            ).fetchone()
        questions = int(today["questions"] or 0)
        contained = int(today["contained"] or 0)
        return {
            "today_questions": questions,
            "today_active_customers": int(today["active_customers"] or 0),
            "contained_count": contained,
            "escalated_count": int(today["escalated"] or 0),
            "containment_rate": round(contained / questions * 100) if questions else None,
            "fallback_count": int(today["fallbacks"] or 0),
            "avg_response_ms": today["avg_latency_ms"],
            "open_cases": int(case_counts["pending"] or 0) + int(case_counts["assigned"] or 0),
            "pending_cases": int(case_counts["pending"] or 0),
            "assigned_cases": int(case_counts["assigned"] or 0),
            "resolved_cases": int(case_counts["resolved"] or 0),
            "overdue_cases": int(case_counts["overdue"] or 0),
            "overdue_minutes": overdue_minutes,
            "all_time_questions": int(all_time["questions"] or 0),
            "tracking_started_at": all_time["tracking_started_at"],
            "metric_definition": "无需同事处理占比=今日未触发交接的顾客提问/今日顾客提问",
        }