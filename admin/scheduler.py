"""admin.scheduler — 营销推广定时任务调度器。

支持两种模式：
  - once: 单次定时发送（指定 datetime）
  - recurring: 周期性发送（cron 风格：minute/hour/day/month/weekday）

任务持久化到 JSON 文件，服务重启后自动恢复。
后台协程每 30 秒扫描一次到期任务。
"""
from __future__ import annotations

import json
import time
import asyncio
import logging
import os
import fcntl
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_TASKS_FILE = Path(__file__).parent.parent / ".campaign_tasks"
_TASKS_LOCK = Path(__file__).parent.parent / ".campaign_tasks.lock"
_EXEC_LOCK = Path(__file__).parent.parent / ".campaign_scheduler.lock"
_SCAN_INTERVAL = 30  # 秒


def _load_tasks() -> list[dict]:
    try:
        return json.loads(_TASKS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_tasks(tasks: list[dict]) -> None:
    _TASKS_LOCK.touch(exist_ok=True)
    with open(_TASKS_LOCK, "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        temp = _TASKS_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, _TASKS_FILE)
        fcntl.flock(lock_file, fcntl.LOCK_UN)


def _new_task_id() -> str:
    import secrets
    return secrets.token_hex(8)


def create_task(
    name: str,
    mode: str,               # "once" | "recurring"
    content: str,
    filters: list[dict],
    logic: str,              # "AND" | "OR"
    strategy: str,           # "all" | "profile"
    schedule: dict,          # once: {datetime: "2026-07-20 10:00"} / recurring: {cron: {...}}
    interval_sec: int = 2,
    dedup_hours: int = 24,
    enabled: bool = True,
) -> dict:
    """创建定时任务并持久化。"""
    tasks = _load_tasks()
    task = {
        "id": _new_task_id(),
        "name": name,
        "mode": mode,
        "content": content,
        "filters": filters,
        "logic": logic,
        "strategy": strategy,
        "schedule": schedule,
        "interval_sec": interval_sec,
        "dedup_hours": dedup_hours,
        "enabled": enabled,
        "created_at": datetime.now().isoformat(),
        "last_run": None,
        "last_result": None,
        "next_run": _calc_next_run(mode, schedule),
        "run_count": 0,
    }
    tasks.append(task)
    _save_tasks(tasks)
    logger.info("定时任务已创建: id=%s name=%s mode=%s", task["id"], name, mode)
    return task


def list_tasks() -> list[dict]:
    return _load_tasks()


def get_task(task_id: str) -> dict | None:
    for t in _load_tasks():
        if t["id"] == task_id:
            return t
    return None


def update_task(task_id: str, updates: dict) -> dict | None:
    tasks = _load_tasks()
    for t in tasks:
        if t["id"] == task_id:
            t.update(updates)
            # 如果调度参数变了，重新计算 next_run
            if "schedule" in updates or "mode" in updates:
                t["next_run"] = _calc_next_run(t["mode"], t["schedule"])
            _save_tasks(tasks)
            return t
    return None


def delete_task(task_id: str) -> bool:
    tasks = _load_tasks()
    new_tasks = [t for t in tasks if t["id"] != task_id]
    if len(new_tasks) == len(tasks):
        return False
    _save_tasks(new_tasks)
    return True


def toggle_task(task_id: str, enabled: bool) -> dict | None:
    return update_task(task_id, {"enabled": enabled})


def _calc_next_run(mode: str, schedule: dict) -> str | None:
    """计算下一次运行时间（ISO 格式字符串）。"""
    now = datetime.now()
    if mode == "once":
        dt_str = schedule.get("datetime", "")
        if not dt_str:
            return None
        try:
            return dt_str  # 单次任务直接返回设定时间
        except Exception:
            return None
    elif mode == "recurring":
        cron = schedule.get("cron", {})
        return _calc_cron_next(now, cron)
    return None


def _calc_cron_next(now: datetime, cron: dict) -> str:
    """简单的 cron 下次时间计算。
    cron 字段: minute, hour, day, month, weekday (每字段为 int 或 "*")
    weekday: 0=周一 ... 6=周日
    """
    # 从当前时间+1分钟开始，逐分钟扫描未来 366 天
    candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    max_scan = now + timedelta(days=366)

    def match(val, target):
        return val == "*" or int(val) == target

    while candidate < max_scan:
        if (match(cron.get("month", "*"), candidate.month) and
            match(cron.get("day", "*"), candidate.day) and
            match(cron.get("weekday", "*"), candidate.weekday()) and
            match(cron.get("hour", "*"), candidate.hour) and
            match(cron.get("minute", "*"), candidate.minute)):
            return candidate.isoformat()
        candidate += timedelta(minutes=1)

    return (now + timedelta(days=1)).isoformat()


# ============================================================
# 后台调度协程
# ============================================================

_scheduler_task: asyncio.Task | None = None


async def start_scheduler():
    """启动后台调度协程（在 FastAPI lifespan 中调用）。"""
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        return
    _scheduler_task = asyncio.create_task(_scheduler_loop())
    logger.info("营销推广定时调度器已启动")


async def stop_scheduler():
    """停止后台调度协程。"""
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        _scheduler_task.cancel()
        try:
            await _scheduler_task
        except asyncio.CancelledError:
            pass
    logger.info("营销推广定时调度器已停止")


async def _scheduler_loop():
    """每 30 秒扫描一次到期任务并执行。"""
    while True:
        try:
            await _scan_and_execute()
        except Exception as e:
            logger.error("调度器扫描异常: %s", e, exc_info=True)
        await asyncio.sleep(_SCAN_INTERVAL)


async def _scan_and_execute():
    """扫描到期任务并执行。"""
    _EXEC_LOCK.touch(exist_ok=True)
    lock_file = open(_EXEC_LOCK, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return
    try:
        await _scan_and_execute_locked()
    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()


async def _scan_and_execute_locked():
    """持有跨进程租约时扫描并执行到期任务。"""
    tasks = _load_tasks()
    now = datetime.now()

    for task in tasks:
        if not task.get("enabled", True):
            continue
        next_run = task.get("next_run")
        if not next_run:
            continue

        try:
            next_dt = datetime.fromisoformat(next_run)
        except Exception:
            continue

        if next_dt <= now:
            # 先持久化执行租约，避免进程在群发中途崩溃后重复执行同一批次
            if task["mode"] == "once":
                reservation = {"enabled": False, "next_run": None, "last_run": now.isoformat()}
            else:
                reservation = {
                    "next_run": _calc_cron_next(now, task["schedule"].get("cron", {})),
                    "last_run": now.isoformat(),
                }
            update_task(task["id"], reservation)

            # 到期，执行
            logger.info("定时任务到期执行: id=%s name=%s", task["id"], task["name"])
            try:
                result = await _execute_campaign(task)
            except Exception as e:
                logger.error("定时任务执行失败: id=%s err=%s", task["id"], e, exc_info=True)
                result = {"error": str(e), "success": 0, "failed": 0, "total": 0}

            # 更新任务状态
            updates = {
                "last_result": result,
                "run_count": task.get("run_count", 0) + 1,
            }
            if task["mode"] == "once":
                # 单次任务执行完后自动禁用
                updates["enabled"] = False
                updates["next_run"] = None
            update_task(task["id"], updates)


async def _execute_campaign(task: dict) -> dict:
    """执行单个营销推广任务：筛选客户 + 发送消息。"""
    from app_factory import build_app_context

    ctx = build_app_context()
    adapter = ctx["adapter"]
    storage = ctx["storage"]

    if not hasattr(adapter, "send_text"):
        return {"error": "当前平台不支持主动发送消息", "success": 0, "failed": 0, "total": 0}

    # 筛选目标客户
    customers = await storage.list_customers(page_size=500, max_pages=5)

    filters = task.get("filters", [])
    logic = task.get("logic", "AND")
    strategy = task.get("strategy", "all")

    if strategy == "all" or not filters:
        matched = customers
    else:
        matched = []
        for c in customers:
            match_results = []
            for f in filters:
                field = f.get("field", "")
                values = f.get("values", [])
                cust_val = str(c.get(field, ""))
                if field in ("客户标签",):
                    matched_any = any(v in cust_val for v in values)
                else:
                    matched_any = cust_val in values
                match_results.append(matched_any)
            if logic == "AND":
                is_match = all(match_results)
            else:
                is_match = any(match_results)
            if is_match:
                matched.append(c)

    # 限制 200 人
    matched = matched[:200]
    user_ids = [c["user_id"] for c in matched]

    if not user_ids:
        return {"total": 0, "success": 0, "skipped": 0, "failed": 0, "error": "无匹配客户"}

    # 去重
    dedup_hours = task.get("dedup_hours", 24)
    dedup_set: set[str] = set()
    if dedup_hours > 0:
        try:
            rows = await storage.list_records(page_size=500, max_pages=3)
            cutoff = int((time.time() - dedup_hours * 3600) * 1000)
            for r in rows:
                if r.get("question") == "【营销推广】" and r.get("time") and r["time"] >= cutoff:
                    dedup_set.add(r.get("user_id", ""))
        except Exception as e:
            logger.warning("去重检查失败(非致命): %s", e)

    # 逐个发送
    interval_sec = task.get("interval_sec", 2)
    success_count = 0
    skip_count = 0
    fail_count = 0

    for uid in user_ids:
        if uid in dedup_set:
            skip_count += 1
            continue
        nickname = ""
        avatar = ""
        gender = 0
        remark = ""
        tags = []
        if hasattr(adapter, "get_full_customer_info"):
            try:
                info = await adapter.get_full_customer_info(uid)
                nickname = info.get("nickname", "")
                avatar = info.get("avatar", "")
                gender = info.get("gender", 0)
                remark = info.get("remark", "")
                tags = info.get("tags", [])
            except Exception:
                pass
        try:
            ok = await adapter.send_text(uid, task["content"])
            if ok:
                success_count += 1
                if hasattr(storage, "save_campaign_message"):
                    try:
                        await storage.save_campaign_message(uid, task["content"], nickname, avatar, gender, remark, tags)
                    except Exception as e:
                        logger.warning("营销推广写入飞书失败: user=%s err=%s", uid, e)
            else:
                fail_count += 1
        except Exception as e:
            fail_count += 1
            logger.warning("定时任务发送失败: user=%s err=%s", uid, e)
        if interval_sec > 0:
            await asyncio.sleep(interval_sec)

    result = {
        "total": len(user_ids),
        "success": success_count,
        "skipped": skip_count,
        "failed": fail_count,
        "executed_at": datetime.now().isoformat(),
    }
    logger.info("定时任务执行完成: id=%s 成功%d 跳过%d 失败%d",
                task["id"], success_count, skip_count, fail_count)
    return result