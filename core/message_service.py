from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any

from core.logger import get_logger
from core.models import StandardMessage, StandardReply

logger = get_logger(__name__)

_DB_PATH = Path(__file__).parent.parent / ".message_queue.db"


class ReliableMessageService:
    """持久化消息队列与统一消费服务。"""

    def __init__(self, agent: Any, storage: Any, adapters: dict[str, Any], db_path: Path = _DB_PATH):
        self.agent = agent
        self.storage = storage
        self.adapters = adapters
        self.db_path = db_path
        self._worker: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        self._llm_limit = asyncio.Semaphore(4)
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._callback_locks: dict[str, asyncio.Lock] = {}
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._next_send_at: dict[str, float] = {}
        self._send_interval = 0.05
        self._managed_tasks: set[asyncio.Task] = set()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS inbox (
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
        return inserted

    def enqueue_callback(self, adapter_name: str, callback_token: str) -> int:
        """持久化平台回调事件，外部消息拉取由消费者异步执行。"""
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO callback_events(adapter_name, callback_token, available_at, created_at) VALUES (?, ?, ?, ?)",
                (adapter_name, callback_token, now, now),
            )
            return int(cur.lastrowid)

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
        if self._worker and not self._worker.done():
            return
        self._stopping.clear()
        self._worker = self.spawn(self._worker_loop(), "message-worker")

    async def stop(self) -> None:
        self._stopping.set()
        if self._worker:
            self._worker.cancel()
        tasks = list(self._managed_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._managed_tasks.clear()

    async def _worker_loop(self) -> None:
        while not self._stopping.is_set():
            callbacks = self._claim_callbacks(limit=10)
            if callbacks:
                await asyncio.gather(*(self._process_callback(row) for row in callbacks))
            rows = self._claim_ready(limit=20)
            if not rows and not callbacks:
                await asyncio.sleep(0.5)
                continue
            await asyncio.gather(*(self._process_row(row) for row in rows))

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
        try:
            adapter_name = row["adapter_name"]
            lock = self._callback_locks.setdefault(adapter_name, asyncio.Lock())
            async with lock:
                adapter = self.adapters[adapter_name]
                messages = await adapter.fetch_new_messages(row["callback_token"])
                self.enqueue(messages, adapter_name)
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
                    "UPDATE inbox SET status='processing', updated_at=? WHERE msg_id=?",
                    [(now, row["msg_id"]) for row in rows],
                )
            return rows

    async def _process_row(self, row: sqlite3.Row) -> None:
        msg = StandardMessage.model_validate_json(row["payload"])
        lock = self._session_locks.setdefault(msg.session_id, asyncio.Lock())
        async with lock:
            try:
                await self._process_message(msg, row["adapter_name"])
            except Exception as exc:
                attempts = int(row["attempts"]) + 1
                delay = min(300, 2 ** min(attempts, 8))
                status = "failed" if attempts >= 8 else "pending"
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE inbox SET status=?, attempts=?, available_at=?, updated_at=?, last_error=? WHERE msg_id=?",
                        (status, attempts, time.time() + delay, time.time(), str(exc)[:1000], msg.msg_id),
                    )
                logger.error("消息处理失败，将%s: msg_id=%s attempts=%d err=%s", "终止" if status == "failed" else "重试", msg.msg_id, attempts, exc)
            else:
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE inbox SET status='done', updated_at=?, last_error=NULL WHERE msg_id=?",
                        (time.time(), msg.msg_id),
                    )

    async def _process_message(self, msg: StandardMessage, adapter_name: str) -> None:
        adapter = self.adapters[adapter_name]
        if hasattr(self.storage, "get_customer_profile"):
            try:
                profile = await self.storage.get_customer_profile(msg.user_id)
                if profile:
                    msg.customer_profile = profile
            except Exception as exc:
                logger.warning("加载客户画像失败: user=%s err=%s", msg.user_id, exc)

        async with self._llm_limit:
            reply = await self.agent.handle(msg)

        result = None
        for attempt in range(3):
            result = await self._rate_limited_send(adapter_name, adapter, reply)
            if result.ok:
                break
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
        if not result or not result.ok:
            raise RuntimeError(f"平台发送失败: {getattr(result, 'error', 'unknown')}")

        await self._post_process(msg, reply, adapter)
        logger.info("消息处理完成: msg_id=%s user=%s intent=%s", msg.msg_id, msg.user_id, reply.meta.intent)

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

    async def _post_process(self, msg: StandardMessage, reply: StandardReply, adapter: Any) -> None:
        try:
            await self.storage.save_qa(msg, reply)
        except Exception as exc:
            logger.error("飞书写入失败: msg_id=%s err=%s", msg.msg_id, exc)

        from admin.config_store import load_config
        cfg = load_config()
        handoff = cfg.get("handoff", {}) or {}
        try:
            if reply.need_human and handoff.get("auto_transfer") and hasattr(adapter, "transfer_to_human"):
                await adapter.transfer_to_human(msg.user_id)
        except Exception as exc:
            logger.error("转人工失败(不重发用户回复): msg_id=%s err=%s", msg.msg_id, exc)
        try:
            if handoff.get("auto_notify") and handoff.get("notify_webhook") and hasattr(adapter, "notify_human"):
                await adapter.notify_human(msg, reply, handoff["notify_webhook"])
        except Exception as exc:
            logger.error("人工通知失败(不重发用户回复): msg_id=%s err=%s", msg.msg_id, exc)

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

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) count FROM inbox GROUP BY status").fetchall()
        return {row["status"]: row["count"] for row in rows}