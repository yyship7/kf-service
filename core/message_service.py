from __future__ import annotations

import asyncio
import inspect
import sqlite3
import time
from pathlib import Path
from typing import Any

from core.logger import get_logger
from core.models import ConversationTurn, StandardMessage, StandardReply
from core.operations_store import OperationsStore, make_customer_key

logger = get_logger(__name__)

_DB_PATH = Path(__file__).parent.parent / ".message_queue.db"


class ReliableMessageService:
    """持久化消息队列与统一消费服务。"""

    def __init__(self, agent: Any, storage: Any, adapters: dict[str, Any], db_path: Path = _DB_PATH):
        self.agent = agent
        self.storage = storage
        self.adapters = adapters
        self.db_path = db_path
        self._message_worker: asyncio.Task | None = None
        self._callback_worker: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        self._inbox_wakeup = asyncio.Event()
        self._callback_wakeup = asyncio.Event()
        self._llm_limit = asyncio.Semaphore(4)
        self._metadata_limit = asyncio.Semaphore(2)
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._callback_locks: dict[str, asyncio.Lock] = {}
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._next_send_at: dict[str, float] = {}
        self._send_interval = 0.05
        self._managed_tasks: set[asyncio.Task] = set()
        self._init_db()
        self.operations = OperationsStore(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            existing_columns = {
                row["name"]: row for row in conn.execute("PRAGMA table_info(inbox)").fetchall()
            }
            if existing_columns and "id" not in existing_columns:
                # 旧表以 msg_id 为全局主键，迁移后保留原ID并按渠道复合去重
                conn.execute("DROP INDEX IF EXISTS idx_inbox_ready")
                conn.execute("ALTER TABLE inbox RENAME TO inbox_legacy")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS inbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    msg_id TEXT NOT NULL,
                    adapter_name TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_error TEXT,
                    UNIQUE(adapter_name, msg_id)
                )"""
            )
            if existing_columns and "id" not in existing_columns:
                conn.execute(
                    """INSERT OR IGNORE INTO inbox
                       (msg_id, adapter_name, payload, status, attempts, available_at,
                        created_at, updated_at, last_error)
                       SELECT msg_id, adapter_name, payload, status, attempts, available_at,
                              created_at, updated_at, last_error
                       FROM inbox_legacy"""
                )
                conn.execute("DROP TABLE inbox_legacy")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_inbox_ready ON inbox(status, available_at)")
            conn.execute("UPDATE inbox SET status='pending' WHERE status='processing'")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS callback_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    adapter_name TEXT NOT NULL,
                    callback_token TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    last_error TEXT
                )"""
            )
            conn.execute("UPDATE callback_events SET status='pending' WHERE status='processing'")
            history_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='conversation_history'"
            ).fetchone()
            history_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(conversation_history)").fetchall()
            }
            history_sql = "".join(((history_row["sql"] if history_row else "") or "").lower().split())
            migrate_history = bool(
                history_row
                and "unique(adapter_name,msg_id,role)" not in history_sql
            )
            if migrate_history:
                # 更早版本可能只有 UNIQUE(msg_id, role)，即使后补 adapter_name 列仍会跨渠道冲突
                conn.execute("DROP INDEX IF EXISTS idx_history_session")
                conn.execute("DROP INDEX IF EXISTS idx_history_message")
                conn.execute("ALTER TABLE conversation_history RENAME TO conversation_history_legacy")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS conversation_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    adapter_name TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    msg_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(adapter_name, msg_id, role)
                )"""
            )
            if migrate_history:
                adapter_expr = (
                    "CASE WHEN adapter_name='' THEN 'official_kf' ELSE adapter_name END"
                    if "adapter_name" in history_columns
                    else "'official_kf'"
                )
                conn.execute(
                    f"""INSERT OR IGNORE INTO conversation_history
                        (adapter_name, session_id, msg_id, role, content, created_at)
                        SELECT {adapter_expr}, session_id, msg_id, role, content, created_at
                        FROM conversation_history_legacy"""
                )
                conn.execute("DROP TABLE conversation_history_legacy")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_session ON conversation_history(adapter_name, session_id, id DESC)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_history_message ON conversation_history(adapter_name, msg_id, role)"
            )

    def enqueue(self, messages: list[StandardMessage], adapter_name: str) -> int:
        now = time.time()
        inserted = 0
        with self._connect() as conn:
            for msg in messages:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO inbox
                    (msg_id, adapter_name, payload, status, attempts, available_at, created_at, updated_at)
                    VALUES (?, ?, ?, 'pending', 0, ?, ?, ?)""",
                    (msg.msg_id, adapter_name, msg.model_dump_json(), now, now, now),
                )
                inserted += cur.rowcount
        adapter = self.adapters.get(adapter_name)
        if adapter and hasattr(adapter, "commit_cursor"):
            adapter.commit_cursor()
        if inserted:
            self._inbox_wakeup.set()
        return inserted

    def enqueue_callback(self, adapter_name: str, callback_token: str) -> int:
        """持久化平台回调事件，外部消息拉取由消费者异步执行。"""
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO callback_events(adapter_name, callback_token, available_at, created_at) VALUES (?, ?, ?, ?)",
                (adapter_name, callback_token, now, now),
            )
            event_id = int(cur.lastrowid)
        self._callback_wakeup.set()
        return event_id

    def spawn(self, coro: Any, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._managed_tasks.add(task)
        task.add_done_callback(self._managed_tasks.discard)
        task.add_done_callback(self._log_task_failure)
        return task

    @staticmethod
    def _log_task_failure(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("后台任务异常: task=%s err=%s", task.get_name(), exc, exc_info=exc)

    async def start(self) -> None:
        if self._message_worker and not self._message_worker.done():
            return
        self._stopping.clear()
        self._message_worker = self.spawn(self._message_worker_loop(), "message-worker")
        self._callback_worker = self.spawn(self._callback_worker_loop(), "callback-worker")

    async def stop(self) -> None:
        self._stopping.set()
        workers = [task for task in (self._message_worker, self._callback_worker) if task]
        for task in workers:
            task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)

        post_tasks = list(self._managed_tasks)
        if post_tasks:
            _, pending = await asyncio.wait(post_tasks, timeout=5.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        self._managed_tasks.clear()
        self._message_worker = None
        self._callback_worker = None

    @staticmethod
    async def _wait_for_work(event: asyncio.Event, timeout: float = 0.5) -> None:
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    async def _callback_worker_loop(self) -> None:
        """独立拉取平台消息，不再阻塞已经入箱的用户消息回复。"""
        while not self._stopping.is_set():
            self._callback_wakeup.clear()
            callbacks = self._claim_callbacks(limit=10)
            if callbacks:
                await asyncio.gather(*(self._process_callback(row) for row in callbacks))
            else:
                await self._wait_for_work(self._callback_wakeup)

    async def _message_worker_loop(self) -> None:
        """独立消费消息；回调重试或重复回调不会延迟已入箱消息。"""
        while not self._stopping.is_set():
            self._inbox_wakeup.clear()
            rows = self._claim_ready(limit=20)
            if rows:
                await asyncio.gather(*(self._process_row(row) for row in rows))
            else:
                await self._wait_for_work(self._inbox_wakeup)

    def _claim_callbacks(self, limit: int) -> list[sqlite3.Row]:
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM callback_events WHERE status='pending' AND available_at<=? ORDER BY id LIMIT ?",
                (now, limit),
            ).fetchall()
            if rows:
                conn.executemany("UPDATE callback_events SET status='processing' WHERE id=?", [(row["id"],) for row in rows])
            return rows

    async def _process_callback(self, row: sqlite3.Row) -> None:
        started = time.perf_counter()
        try:
            adapter_name = row["adapter_name"]
            lock = self._callback_locks.setdefault(adapter_name, asyncio.Lock())
            async with lock:
                adapter = self.adapters[adapter_name]
                messages = await adapter.fetch_new_messages(row["callback_token"])
                inserted = self.enqueue(messages, adapter_name)
            total_ms = int((time.perf_counter() - started) * 1000)
            logger.info(
                "回调消息已入队: adapter=%s event_id=%s fetched=%d inserted=%d callback_ms=%d",
                adapter_name, row["id"], len(messages), inserted, total_ms,
            )
        except Exception as exc:
            attempts = int(row["attempts"]) + 1
            status = "failed" if attempts >= 8 else "pending"
            with self._connect() as conn:
                conn.execute(
                    "UPDATE callback_events SET status=?, attempts=?, available_at=?, last_error=? WHERE id=?",
                    (status, attempts, time.time() + min(300, 2 ** attempts), str(exc)[:1000], row["id"]),
                )
            logger.error("回调拉取失败，将%s: adapter=%s err=%s", "终止" if status == "failed" else "重试", row["adapter_name"], exc)
        else:
            with self._connect() as conn:
                conn.execute("UPDATE callback_events SET status='done', last_error=NULL WHERE id=?", (row["id"],))

    def _claim_ready(self, limit: int) -> list[sqlite3.Row]:
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM inbox WHERE status='pending' AND available_at<=? ORDER BY created_at LIMIT ?",
                (now, limit),
            ).fetchall()
            if rows:
                conn.executemany(
                    "UPDATE inbox SET status='processing', updated_at=? WHERE id=?",
                    [(now, row["id"]) for row in rows],
                )
            return rows

    def _load_history(
        self, adapter_name: str, session_id: str, max_turns: int = 20
    ) -> list[ConversationTurn]:
        """读取最近10轮已成功发送的问答；倒序限量后恢复时间顺序。"""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT role, content FROM conversation_history
                   WHERE adapter_name=? AND session_id=? ORDER BY id DESC LIMIT ?""",
                (adapter_name, session_id, max_turns),
            ).fetchall()
        return [ConversationTurn(role=row["role"], content=row["content"]) for row in reversed(rows)]

    def _save_history(
        self, adapter_name: str, msg: StandardMessage, reply: StandardReply
    ) -> None:
        """回复发送成功后再保存，避免把客户未收到的回复写入上下文。"""
        now = time.time()
        with self._connect() as conn:
            conn.executemany(
                """INSERT OR IGNORE INTO conversation_history
                   (adapter_name, session_id, msg_id, role, content, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (adapter_name, msg.session_id, msg.msg_id, "user", msg.content, now),
                    (adapter_name, msg.session_id, msg.msg_id, "assistant", reply.content, now + 0.000001),
                ],
            )

    async def _process_row(self, row: sqlite3.Row) -> None:
        msg = StandardMessage.model_validate_json(row["payload"])
        session_key = f"{row['adapter_name']}:{msg.session_id}"
        lock = self._session_locks.setdefault(session_key, asyncio.Lock())
        async with lock:
            try:
                await self._process_message(msg, row["adapter_name"], float(row["created_at"]))
            except Exception as exc:
                attempts = int(row["attempts"]) + 1
                delay = min(300, 2 ** min(attempts, 8))
                status = "failed" if attempts >= 8 else "pending"
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE inbox SET status=?, attempts=?, available_at=?, updated_at=?, last_error=? WHERE id=?",
                        (status, attempts, time.time() + delay, time.time(), str(exc)[:1000], row["id"]),
                    )
                logger.error("消息处理失败，将%s: msg_id=%s attempts=%d err=%s", "终止" if status == "failed" else "重试", msg.msg_id, attempts, exc)
            else:
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE inbox SET status='done', updated_at=?, last_error=NULL WHERE id=?",
                        (time.time(), row["id"]),
                    )

    async def _process_message(self, msg: StandardMessage, adapter_name: str, queued_at: float) -> None:
        started = time.perf_counter()
        adapter = self.adapters[adapter_name]
        customer_key = make_customer_key(adapter_name, msg.user_id)
        msg.conversation_history = self._load_history(adapter_name, msg.session_id)
        if hasattr(self.storage, "get_cached_customer_profile"):
            try:
                profile = self.storage.get_cached_customer_profile(customer_key)
                if profile:
                    msg.customer_profile = profile
            except Exception as exc:
                logger.warning("读取客户画像缓存失败: customer=%s err=%s", customer_key, exc)

        llm_started = time.perf_counter()
        async with self._llm_limit:
            reply = await self.agent.handle(msg)
        llm_ms = int((time.perf_counter() - llm_started) * 1000)

        result = None
        send_started = time.perf_counter()
        for attempt in range(3):
            result = await self._rate_limited_send(adapter_name, adapter, reply)
            if result.ok:
                break
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
        if not result or not result.ok:
            raise RuntimeError(f"平台发送失败: {getattr(result, 'error', 'unknown')}")

        try:
            self._save_history(adapter_name, msg, reply)
        except Exception as exc:
            logger.error(
                "会话历史写入失败(不重发用户回复): msg_id=%s err=%s",
                msg.msg_id, exc,
            )

        send_ms = int((time.perf_counter() - send_started) * 1000)
        total_ms = int((time.perf_counter() - started) * 1000)
        queue_wait_ms = max(0, int((time.time() - queued_at) * 1000) - total_ms)
        try:
            self.operations.record_interaction(msg, reply, adapter_name, total_ms)
        except Exception as exc:
            logger.error("运营指标写入失败(不重发用户回复): msg_id=%s err=%s", msg.msg_id, exc)
        logger.info(
            "用户回复已发送: msg_id=%s user=%s intent=%s queue_wait_ms=%d llm_ms=%d send_ms=%d total_ms=%d fallback=%s",
            msg.msg_id, msg.user_id, reply.meta.intent, queue_wait_ms,
            llm_ms, send_ms, total_ms, reply.meta.is_fallback,
        )
        self.spawn(
            self._post_process(msg, reply, adapter, adapter_name),
            f"post-process-{msg.msg_id}",
        )

    async def _rate_limited_send(self, adapter_name: str, adapter: Any, reply: StandardReply):
        """按平台串行节流，默认限制为每秒最多20次发送。"""
        lock = self._send_locks.setdefault(adapter_name, asyncio.Lock())
        async with lock:
            now = asyncio.get_running_loop().time()
            wait_for = self._next_send_at.get(adapter_name, now) - now
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            result = await adapter.send(reply)
            self._next_send_at[adapter_name] = asyncio.get_running_loop().time() + self._send_interval
            return result

    async def _post_process(
        self, msg: StandardMessage, reply: StandardReply, adapter: Any, adapter_name: str
    ) -> None:
        from admin.config_store import load_config
        cfg = load_config()
        handoff = cfg.get("handoff", {}) or {}
        customer_key = make_customer_key(adapter_name, msg.user_id)
        case_id: str | None = None
        if reply.need_human:
            try:
                case_id = self.operations.open_handoff_case(msg, reply, adapter_name)
            except Exception as exc:
                logger.error("交接工单创建失败: msg_id=%s err=%s", msg.msg_id, exc)

        transfer_status = "disabled"
        try:
            if reply.need_human and handoff.get("auto_transfer"):
                if hasattr(adapter, "transfer_to_human"):
                    transferred = await adapter.transfer_to_human(msg.user_id)
                    transfer_status = "success" if transferred else "failed"
                else:
                    transfer_status = "unsupported"
        except Exception as exc:
            transfer_status = "failed"
            logger.error("转人工失败(不重发用户回复): msg_id=%s err=%s", msg.msg_id, exc)
        if case_id:
            try:
                self.operations.update_case_delivery(
                    case_id, transfer_status=transfer_status
                )
            except Exception as exc:
                logger.error(
                    "交接工单转接状态更新失败: case=%s msg_id=%s err=%s",
                    case_id, msg.msg_id, exc,
                )

        notification_status = "disabled"
        try:
            if handoff.get("auto_notify") and handoff.get("notify_webhook"):
                if hasattr(adapter, "notify_human"):
                    await adapter.notify_human(msg, reply, handoff["notify_webhook"])
                    notification_status = "success"
                else:
                    notification_status = "unsupported"
        except Exception as exc:
            notification_status = "failed"
            logger.error("人工通知失败(不重发用户回复): msg_id=%s err=%s", msg.msg_id, exc)
        if case_id:
            try:
                self.operations.update_case_delivery(
                    case_id, notification_status=notification_status
                )
            except Exception as exc:
                logger.error(
                    "交接工单通知状态更新失败: case=%s msg_id=%s err=%s",
                    case_id, msg.msg_id, exc,
                )

        await self._enrich_customer(msg, adapter)
        if case_id and msg.customer_name:
            try:
                self.operations.update_case_customer(case_id, msg.customer_name)
            except Exception as exc:
                logger.error(
                    "交接工单客户信息更新失败: case=%s msg_id=%s err=%s",
                    case_id, msg.msg_id, exc,
                )

        record_ref: Any = None
        try:
            save_qa = self.storage.save_qa
            if "adapter_name" in inspect.signature(save_qa).parameters:
                record_ref = await save_qa(msg, reply, adapter_name=adapter_name)
            else:
                record_ref = await save_qa(msg, reply)
        except Exception as exc:
            logger.error("飞书写入失败: msg_id=%s err=%s", msg.msg_id, exc)

        if hasattr(self.agent, "enrich_metadata"):
            try:
                async with self._metadata_limit:
                    reply.meta = await self.agent.enrich_metadata(msg, reply)
                if record_ref and hasattr(self.storage, "update_qa_metadata"):
                    await self.storage.update_qa_metadata(record_ref, reply)
            except Exception as exc:
                logger.error("异步画像处理失败(不影响用户回复): msg_id=%s err=%s", msg.msg_id, exc)
        if hasattr(self.storage, "remember_customer_profile"):
            self.storage.remember_customer_profile(customer_key, reply)

        upgrade = cfg.get("upgrade", {}) or {}
        if not upgrade.get("enabled") or not hasattr(adapter, "upgrade_service"):
            return
        mode = upgrade.get("mode", "auto")
        should_upgrade = mode == "auto" and upgrade.get("auto_intent") and reply.meta.purchase_intent == "高"
        if mode == "keyword":
            should_upgrade = any(keyword in msg.content for keyword in upgrade.get("trigger_keywords", []))
        if not should_upgrade:
            return
        try:
            ok = await adapter.upgrade_service(
                external_userid=msg.user_id,
                userid=upgrade.get("upgrade_userid", ""),
                type=upgrade.get("upgrade_type", "member"),
                group_chat_id=upgrade.get("upgrade_group_chat_id", ""),
            )
            if ok and upgrade.get("upgrade_message"):
                await adapter.send_text(msg.user_id, upgrade["upgrade_message"])
        except Exception as exc:
            logger.error("升级服务失败(不重发用户回复): msg_id=%s err=%s", msg.msg_id, exc)

    @staticmethod
    async def _enrich_customer(msg: StandardMessage, adapter: Any) -> None:
        """回复发送后再补全客户资料，避免微信客户接口拖慢用户可见回复。"""
        getter = getattr(adapter, "get_full_customer_info", None)
        if getter is None:
            getter = getattr(adapter, "get_customer_info", None)
        if getter is None:
            return
        try:
            info = await asyncio.wait_for(getter(msg.user_id), timeout=5.0)
        except Exception as exc:
            logger.warning("后台补全客户资料失败: user=%s err=%s", msg.user_id, exc)
            return
        if not info:
            return
        msg.customer_name = info.get("nickname") or info.get("name") or msg.customer_name
        msg.customer_avatar = info.get("avatar") or msg.customer_avatar
        msg.customer_gender = info.get("gender") or msg.customer_gender
        msg.customer_remark = info.get("remark") or msg.customer_remark
        msg.customer_tags = info.get("tags") or msg.customer_tags

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) count FROM inbox GROUP BY status").fetchall()
        return {row["status"]: row["count"] for row in rows}