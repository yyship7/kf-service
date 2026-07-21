"""admin.api — 管理页后端 API（FastAPI router，挂到 webhook 服务的 /admin 下）。

端点（都需 X-Admin-Token 头鉴权，除 /admin 静态页与登录）：
  POST /admin/api/login              口令登录，返回 token
  GET  /admin/api/config             读全部配置（agent + handoff）
  PUT  /admin/api/agent              更新 agent 配置（模型/温度/自定义人设）
  PUT  /admin/api/handoff            更新关联人工策略
  GET  /admin/api/knowledge          知识库文件列表
  POST /admin/api/knowledge          新建/覆盖知识库文件
  DELETE /admin/api/knowledge/{name} 删除知识库文件
  GET  /admin/api/records            交互记录（从飞书读）

鉴权方案：登录口令正确则签发一个 token，持久化到 admin_tokens.json 文件，
服务重启后 token 仍然有效（改进 #2）。
"""
from __future__ import annotations

import json
import secrets
import time
import asyncio
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Body, UploadFile, File
from pydantic import BaseModel, Field

from admin.config_store import load_config, update_section, save_config, is_default_password
from admin import kb_store
from core.logger import get_logger
from core.operations_store import (
    OperationsStore, PLATFORM_LABELS, make_customer_key, split_customer_key,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/api")
_operations = OperationsStore()

# token 持久化文件（进程重启后仍有效）
_TOKEN_FILE = Path(__file__).parent.parent / ".admin_tokens"
_TOKEN_TTL = 86400  # 24 小时过期


def _load_tokens() -> dict:
    """从文件加载有效 token（含签发时间，用于 TTL 过期判断）。"""
    try:
        data = json.loads(_TOKEN_FILE.read_text(encoding="utf-8"))
        now = time.time()
        # 过滤过期 token
        return {k: v for k, v in data.items() if now - v < _TOKEN_TTL}
    except Exception:
        return {}


def _save_tokens(tokens: dict) -> None:
    _TOKEN_FILE.write_text(json.dumps(tokens, ensure_ascii=False), encoding="utf-8")


def _check(token: str | None):
    tokens = _load_tokens()
    if not token or token not in tokens:
        raise HTTPException(status_code=401, detail="未授权，请先登录")
    # 续期
    tokens[token] = time.time()
    _save_tokens(tokens)


class LoginReq(BaseModel):
    password: str


@router.post("/login")
async def login(req: LoginReq):
    cfg = load_config()
    if req.password != cfg.get("admin_password"):
        logger.warning("管理页登录失败：口令错误")
        raise HTTPException(status_code=403, detail="口令错误")
    tok = secrets.token_urlsafe(24)
    tokens = _load_tokens()
    tokens[tok] = time.time()
    _save_tokens(tokens)
    logger.info("管理页登录成功，签发 token")
    return {"token": tok, "is_default_password": is_default_password()}


@router.get("/config")
async def get_config(x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    cfg = load_config()
    cfg = dict(cfg)
    cfg.pop("admin_password", None)  # 不回传口令
    return cfg


class AgentCfg(BaseModel):
    model: Literal["deepseek-chat", "deepseek-v4-flash", "hy3"] | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    system_prompt: str | None = Field(default=None, max_length=30000)
    extra_persona: str | None = Field(default=None, max_length=10000)
    web_search_enabled: bool | None = None
    message_coalesce_seconds: float | None = Field(default=None, ge=0, le=10)
    reply_delivery_mode: Literal["merge", "split"] | None = None
    reply_split_interval_seconds: float | None = Field(default=None, ge=0, le=5)


@router.put("/agent")
async def put_agent(cfg: AgentCfg, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    vals = {k: v for k, v in cfg.dict().items() if v is not None}
    update_section("agent", vals)
    logger.info("agent 配置已更新: %s", vals)
    return {"ok": True}


class HandoffCfg(BaseModel):
    enabled: bool | None = None
    contact_type: str | None = None
    contact_value: str | None = None
    trigger_keywords: list[str] | None = None
    reply_template: str | None = None
    auto_transfer: bool | None = None
    notify_webhook: str | None = None
    auto_notify: bool | None = None
    overdue_minutes: int | None = Field(default=None, ge=1, le=1440)


class HumanReplyReq(BaseModel):
    user_id: str = Field(default="", max_length=256)
    customer_key: str = Field(default="", max_length=512)
    platform: str = Field(default="official_kf", max_length=64)
    content: str = Field(min_length=1, max_length=2000)
    assignee: str = Field(default="后台同事", min_length=1, max_length=100)
    resolve_cases: bool = True


def _resolve_customer_target(
    customer_key: str = "", user_id: str = "", platform: str = "official_kf"
) -> tuple[str, str, str]:
    """解析实际渠道与平台用户ID，并返回规范 customer_key。"""
    if customer_key:
        adapter_name, raw_user_id = split_customer_key(customer_key, platform)
    else:
        adapter_name, raw_user_id = platform or "official_kf", user_id
    if not raw_user_id:
        raise HTTPException(status_code=400, detail="缺少客户标识")
    return adapter_name, raw_user_id, make_customer_key(adapter_name, raw_user_id)


def _handoff_overdue_minutes() -> int:
    """返回统一工单超时阈值，异常配置回退为 30 分钟。"""
    handoff = load_config().get("handoff", {}) or {}
    try:
        return max(1, min(1440, int(handoff.get("overdue_minutes", 30) or 30)))
    except (TypeError, ValueError):
        return 30


@router.post("/human-reply")
async def human_reply(req: HumanReplyReq, x_admin_token: str | None = Header(None)):
    """按客户来源渠道发送同事回复，并关闭该客户未完成的交接工单。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    ctx = build_app_context()
    adapter_name, user_id, customer_key = _resolve_customer_target(
        req.customer_key, req.user_id, req.platform
    )
    adapter = ctx.get("adapters", {}).get(adapter_name)
    storage = ctx["storage"]
    if adapter is None:
        raise HTTPException(status_code=400, detail=f"客户来源渠道未启用：{adapter_name}")
    if not hasattr(adapter, "send_text"):
        raise HTTPException(status_code=500, detail="该渠道不支持后台直发消息")
    ok = await adapter.send_text(user_id, req.content)
    if not ok:
        raise HTTPException(status_code=502, detail="发送失败，请检查对应客服渠道与会话窗口")
    post_send_warnings: list[str] = []

    nickname = ""
    avatar = ""
    gender = 0
    remark = ""
    tags: list = []
    getter = getattr(adapter, "get_full_customer_info", None) or getattr(
        adapter, "get_customer_info", None
    )
    if getter:
        try:
            info = await getter(user_id) or {}
            nickname = info.get("nickname") or info.get("name") or ""
            avatar = info.get("avatar", "")
            gender = info.get("gender", 0)
            remark = info.get("remark", "")
            tags = info.get("tags", [])
        except Exception as exc:
            logger.warning("人工回复后补全客户信息失败: customer=%s err=%s", customer_key, exc)

    feishu_ok = False
    if hasattr(storage, "save_human_reply"):
        try:
            feishu_ok = await storage.save_human_reply(
                user_id, req.content, nickname, avatar, gender, remark, tags,
                adapter_name=adapter_name, assignee=req.assignee,
            )
        except Exception as exc:
            post_send_warnings.append("飞书回复留痕未同步")
            logger.warning("人工回复写入飞书失败: customer=%s err=%s", customer_key, exc)
        else:
            if not feishu_ok:
                post_send_warnings.append("飞书回复留痕未同步")
    else:
        post_send_warnings.append("飞书回复留痕未同步")

    resolved_cases = 0
    resolved_records = 0
    if req.resolve_cases:
        try:
            resolved_cases = _operations.resolve_customer_cases(
                customer_key, req.assignee, "已通过后台回复客户"
            )
        except Exception as exc:
            post_send_warnings.append("本地工单状态未同步")
            logger.error(
                "人工回复已发送，但本地工单关闭失败: customer=%s err=%s",
                customer_key,
                exc,
            )
        if hasattr(storage, "resolve_pending_records"):
            try:
                resolved_records = await storage.resolve_pending_records(
                    customer_key, req.assignee, "已通过后台回复客户"
                )
            except Exception as exc:
                post_send_warnings.append("飞书待处理状态未同步")
                logger.warning("飞书待处理记录关闭失败: customer=%s err=%s", customer_key, exc)
    logger.info(
        "人工干预回复: customer=%s assignee=%s cases=%d feishu=%s",
        customer_key, req.assignee, resolved_cases, feishu_ok,
    )
    return {
        "ok": True,
        "platform": adapter_name,
        "customer_key": customer_key,
        "feishu_saved": feishu_ok,
        "resolved_cases": resolved_cases,
        "resolved_records": resolved_records,
        "warnings": post_send_warnings,
    }


@router.put("/handoff")
async def put_handoff(cfg: HandoffCfg, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    vals = {k: v for k, v in cfg.dict().items() if v is not None}
    update_section("handoff", vals)
    logger.info("handoff 配置已更新")
    return {"ok": True}


# ---- 升级服务配置 ----

class UpgradeCfg(BaseModel):
    enabled: bool | None = None
    mode: str | None = None            # "auto" / "manual" / "keyword"
    trigger_keywords: list[str] | None = None
    auto_intent: bool | None = None
    upgrade_userid: str | None = None
    upgrade_type: str | None = None     # "member" / "group_chat"
    upgrade_group_chat_id: str | None = None
    upgrade_message: str | None = None


@router.get("/upgrade")
async def get_upgrade(x_admin_token: str | None = Header(None)):
    """读取升级服务配置。"""
    _check(x_admin_token)
    cfg = load_config()
    return cfg.get("upgrade", {})


@router.put("/upgrade")
async def put_upgrade(cfg: UpgradeCfg, x_admin_token: str | None = Header(None)):
    """更新升级服务配置。"""
    _check(x_admin_token)
    vals = {k: v for k, v in cfg.dict().items() if v is not None}
    update_section("upgrade", vals)
    logger.info("upgrade 配置已更新: %s", vals)
    return {"ok": True}


@router.get("/upgrade/config")
async def get_upgrade_wechat_config(x_admin_token: str | None = Header(None)):
    """查询微信侧升级服务配置（哪些成员/群在升级范围内）。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    ctx = build_app_context()
    adapter = ctx["adapter"]
    if not hasattr(adapter, "get_upgrade_service_config"):
        raise HTTPException(status_code=500, detail="当前平台不支持升级服务")
    config = await adapter.get_upgrade_service_config()
    return {"config": config}


class ManualUpgradeReq(BaseModel):
    user_id: str          # 客户 external_userid
    userid: str = ""      # 指定升级到的企业成员ID（可选，为空自动分配）
    type: str = "member"  # "member" / "group_chat"
    group_chat_id: str = ""


@router.post("/upgrade/send")
async def manual_upgrade(req: ManualUpgradeReq, x_admin_token: str | None = Header(None)):
    """手动触发升级服务邀请（管理后台干预用）。
    向指定客户发送添加企业成员为联系人的邀请卡片。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    ctx = build_app_context()
    adapter = ctx["adapter"]
    if not hasattr(adapter, "upgrade_service"):
        raise HTTPException(status_code=500, detail="当前平台不支持升级服务")
    ok = await adapter.upgrade_service(
        external_userid=req.user_id,
        userid=req.userid,
        type=req.type,
        group_chat_id=req.group_chat_id,
    )
    if not ok:
        raise HTTPException(status_code=500, detail="升级服务邀请发送失败，请检查微信客服API配置")
    logger.info("手动升级服务: user=%s type=%s", req.user_id, req.type)
    return {"ok": True}


class PasswordReq(BaseModel):
    new_password: str


@router.put("/password")
async def change_password(req: PasswordReq, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="口令至少6位")
    save_config({"admin_password": req.new_password})
    logger.info("管理口令已修改")
    return {"ok": True}


@router.get("/knowledge")
async def list_kb(x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    return {"files": kb_store.list_files()}


class KbFile(BaseModel):
    name: str
    content: str


@router.post("/knowledge")
async def save_kb(f: KbFile, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    return kb_store.save_file(f.name, f.content)


@router.get("/knowledge/content")
async def read_kb(name: str, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    try:
        return {"name": name, "content": kb_store.read_file(name)}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件不存在")


@router.delete("/knowledge/{name}")
async def del_kb(name: str, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    ok = kb_store.delete_file(name)
    if not ok:
        raise HTTPException(status_code=404, detail="文件不存在")
    return {"ok": True}


@router.post("/knowledge/upload")
async def upload_kb(file: UploadFile = File(...), x_admin_token: str | None = Header(None)):
    """上传文件到知识库（支持 PDF/Word/Excel/CSV/JSON/MD/TXT 等）。"""
    _check(x_admin_token)
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    # 限制 10MB
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="文件不能超过 10MB")
    try:
        result = kb_store.save_upload(file.filename or "upload.md", data)
    except kb_store.KnowledgeExtractionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    logger.info(
        "知识库文件已解析并建立索引: %s (%d bytes, %d chars)",
        result["name"], result["size"], result.get("extracted_chars", 0),
    )
    return result


@router.get("/records")
async def get_records(x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    from app_factory import build_app_context
    store = build_app_context()["storage"]
    rows = await store.list_records(page_size=100)
    return {"records": rows}


@router.get("/customers")
async def get_customers(x_admin_token: str | None = Header(None)):
    """按渠道客户标识分组返回客户卡片，并附带未关闭工单。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    store = build_app_context()["storage"]
    customers = await store.list_customers(page_size=500, max_pages=5)
    overdue_minutes = _handoff_overdue_minutes()
    open_cases = _operations.open_cases_by_customer(overdue_minutes)
    for customer in customers:
        cases = open_cases.get(customer.get("customer_key", ""), [])
        customer["open_cases"] = cases
        customer["open_case_count"] = len(cases)
        customer["overdue_case_count"] = sum(1 for case in cases if case.get("overdue"))
    return {"customers": customers}


@router.get("/overview")
async def get_overview(x_admin_token: str | None = Header(None)):
    """返回严格基于顾客提问和交接工单计算的运营指标。"""
    _check(x_admin_token)
    return _operations.overview_metrics(_handoff_overdue_minutes())


@router.get("/handoff-cases")
async def list_handoff_cases(
    status: str = "open", x_admin_token: str | None = Header(None)
):
    _check(x_admin_token)
    if status not in {"open", "all", "pending", "assigned", "resolved"}:
        raise HTTPException(status_code=400, detail="不支持的工单状态")
    cases = _operations.list_cases(
        status, overdue_minutes=_handoff_overdue_minutes()
    )
    return {"cases": cases, "total": len(cases)}


class CaseActionReq(BaseModel):
    assignee: str = Field(default="后台同事", min_length=1, max_length=100)
    note: str = Field(default="", max_length=2000)


@router.post("/handoff-cases/{case_id}/claim")
async def claim_handoff_case(
    case_id: str, req: CaseActionReq, x_admin_token: str | None = Header(None)
):
    _check(x_admin_token)
    case = _operations.claim_case(
        case_id, req.assignee, overdue_minutes=_handoff_overdue_minutes()
    )
    if not case:
        raise HTTPException(status_code=404, detail="工单不存在或已关闭")
    from app_factory import build_app_context
    store = build_app_context()["storage"]
    updated_records = 0
    if hasattr(store, "claim_pending_records"):
        try:
            updated_records = await store.claim_pending_records(
                case["customer_key"], req.assignee, case.get("msg_id", "")
            )
        except Exception as exc:
            logger.warning("工单接单后同步飞书失败: case=%s err=%s", case_id, exc)
    return {"ok": True, "case": case, "updated_records": updated_records}


@router.post("/handoff-cases/{case_id}/resolve")
async def resolve_handoff_case(
    case_id: str, req: CaseActionReq, x_admin_token: str | None = Header(None)
):
    _check(x_admin_token)
    current = _operations.get_case(case_id, _handoff_overdue_minutes())
    if not current:
        raise HTTPException(status_code=404, detail="工单不存在")
    if current.get("status") == "resolved":
        raise HTTPException(status_code=409, detail="工单已关闭")
    case = _operations.resolve_case(
        case_id, req.assignee, req.note,
        overdue_minutes=_handoff_overdue_minutes(),
    )
    if not case:
        raise HTTPException(status_code=409, detail="工单状态已变化，请刷新后重试")
    from app_factory import build_app_context
    store = build_app_context()["storage"]
    updated_records = 0
    if hasattr(store, "resolve_pending_records"):
        try:
            updated_records = await store.resolve_pending_records(
                current["customer_key"], req.assignee, req.note or "后台同事已完成处理"
            )
        except Exception as exc:
            logger.warning("工单关闭后同步飞书失败: case=%s err=%s", case_id, exc)
    return {"ok": True, "case": case, "updated_records": updated_records}


# ============================================================
# 营销推广群发
# ============================================================

# 画像字段 → 中文标签 的映射，供前端筛选条件选择
_PROFILE_LABELS = {
    "购买意愿": ["高", "中", "低", "无"],
    "性格倾向": ["急躁型", "温和型", "犹豫型", "理性型"],
    "沟通偏好": ["简洁", "详细", "友好", "专业"],
    "产品关注点": ["价格", "质量", "功能", "服务", "其他"],
    "价格敏感度": ["高", "中", "低"],
    "决策阶段": ["认知", "考虑", "对比", "决策", "复购"],
    "服务偏好": ["自助", "人工", "混合"],
    "情感倾向": ["积极", "中性", "消极"],
}

# 基本属性筛选选项
_BASIC_LABELS = {
    "客户性别": ["男", "女", "未知"],
    "客户标签": [],  # 动态值，从客户数据中提取
    "情绪风险": ["正常", "不满", "需预警"],
    "意图标签": ["咨询价格", "投诉", "售后", "物流", "其他"],
}


@router.get("/campaign/filters")
async def get_campaign_filters(x_admin_token: str | None = Header(None)):
    """获取可用的筛选条件选项（画像标签 + 基本属性）。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    store = build_app_context()["storage"]
    customers = await store.list_customers(page_size=500, max_pages=5)

    # 从客户数据中提取动态值（如客户标签）
    dynamic_tags = set()
    for c in customers:
        if c.get("tags"):
            for t in str(c["tags"]).split("、"):
                t = t.strip()
                if t:
                    dynamic_tags.add(t)
    _BASIC_LABELS["客户标签"] = sorted(dynamic_tags)

    return {
        "profile_labels": _PROFILE_LABELS,
        "basic_labels": _BASIC_LABELS,
    }


@router.post("/campaign/preview")
async def campaign_preview(req: dict = Body(...), x_admin_token: str | None = Header(None)):
    """预览筛选结果：根据筛选条件返回匹配的客户列表（不发送消息）。
    
    筛选条件格式：
    {
      "filters": [
        {"field": "购买意愿", "values": ["高", "中"]},
        {"field": "价格敏感度", "values": ["低"]},
        {"field": "客户性别", "values": ["女"]}
      ],
      "logic": "AND"  // AND=全部满足, OR=任一满足
    }
    
    特殊值 "ALL" 表示选择全部客户。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    store = build_app_context()["storage"]
    customers = await store.list_customers(page_size=500, max_pages=5)

    filters = req.get("filters", [])
    logic = req.get("logic", "AND")

    if not filters:
        return {"total": len(customers), "customers": customers}

    matched = []
    for c in customers:
        match_results = []
        for f in filters:
            field = f.get("field", "")
            values = f.get("values", [])
            cust_val = str(c.get(field, ""))
            # 标签字段可能包含多个值（用、分隔），需要包含匹配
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

    return {"total": len(matched), "customers": matched}


class CampaignSendReq(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    user_ids: list[str] = Field(min_length=1, max_length=200)
    interval_sec: int = Field(default=2, ge=1, le=60)
    dedup_hours: int = Field(default=24, ge=0, le=720)

_CAMPAIGN_JOBS: dict[str, dict] = {}
_CAMPAIGN_TASKS: set[asyncio.Task] = set()

async def stop_campaign_jobs(timeout: float = 10.0) -> None:
    """服务关闭时有限等待即时群发任务，超时后安全取消并回收。"""
    tasks = list(_CAMPAIGN_TASKS)
    if not tasks:
        return
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    _CAMPAIGN_TASKS.clear()

async def _run_campaign_job(job_id: str, req: CampaignSendReq) -> None:
    _CAMPAIGN_JOBS[job_id]["status"] = "running"
    try:
        result = await _send_campaign(req)
        _CAMPAIGN_JOBS[job_id].update(status="completed", result=result)
    except Exception as exc:
        logger.exception("营销推广后台任务失败: job_id=%s", job_id)
        _CAMPAIGN_JOBS[job_id].update(status="failed", error=str(exc))

async def _send_campaign(req: CampaignSendReq) -> dict:
    """执行实际群发，供即时后台作业复用。"""
    return await _campaign_send_impl(req)

@router.post("/campaign/send")
async def campaign_send(req: CampaignSendReq, x_admin_token: str | None = Header(None)):
    """创建后台群发作业并立即返回作业ID。"""
    _check(x_admin_token)
    job_id = uuid.uuid4().hex
    _CAMPAIGN_JOBS[job_id] = {"id": job_id, "status": "pending", "created_at": time.time()}
    task = asyncio.create_task(_run_campaign_job(job_id, req), name=f"campaign-{job_id}")
    _CAMPAIGN_TASKS.add(task)
    task.add_done_callback(_CAMPAIGN_TASKS.discard)
    return {"accepted": True, "job_id": job_id, "status": "pending"}

@router.get("/campaign/jobs/{job_id}")
async def get_campaign_job(job_id: str, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    job = _CAMPAIGN_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="群发任务不存在")
    return job

async def _campaign_send_impl(req: CampaignSendReq) -> dict:
    """逐个解析渠道客户标识并通过对应适配器发送。"""
    if not req.content.strip():
        raise HTTPException(status_code=400, detail="消息内容不能为空")
    if not req.user_ids:
        raise HTTPException(status_code=400, detail="请选择至少一个客户")
    if len(req.user_ids) > 200:
        raise HTTPException(status_code=400, detail="单次最多发送200人，请分批操作")

    from app_factory import build_app_context
    ctx = build_app_context()
    adapters = ctx.get("adapters", {})
    storage = ctx["storage"]

    dedup_set: set[str] = set()
    if req.dedup_hours > 0 and hasattr(storage, "list_records"):
        try:
            rows = await storage.list_records(page_size=500, max_pages=3)
            cutoff = int((time.time() - req.dedup_hours * 3600) * 1000)
            for row in rows:
                if (
                    row.get("question") == "【营销推广】"
                    and row.get("time") and row["time"] >= cutoff
                ):
                    dedup_set.add(row.get("customer_key", ""))
        except Exception as exc:
            logger.warning("去重检查失败(非致命): %s", exc)

    results = []
    success_count = 0
    skip_count = 0
    fail_count = 0
    for index, target in enumerate(req.user_ids):
        adapter_name, user_id = split_customer_key(target)
        customer_key = make_customer_key(adapter_name, user_id)
        platform_label = PLATFORM_LABELS.get(adapter_name, adapter_name)
        adapter = adapters.get(adapter_name)
        base_result = {
            "customer_key": customer_key,
            "user_id": user_id,
            "platform": adapter_name,
            "platform_label": platform_label,
        }
        if customer_key in dedup_set:
            results.append({
                **base_result,
                "status": "skipped",
                "reason": f"{req.dedup_hours}小时内已通过该渠道发送过",
            })
            skip_count += 1
            continue
        if adapter is None or not hasattr(adapter, "send_text"):
            results.append({
                **base_result,
                "status": "failed",
                "reason": f"渠道未启用或不支持主动发送：{platform_label}",
            })
            fail_count += 1
            continue

        nickname = ""
        avatar = ""
        gender = 0
        remark = ""
        tags: list = []
        getter = getattr(adapter, "get_full_customer_info", None) or getattr(
            adapter, "get_customer_info", None
        )
        if getter:
            try:
                info = await getter(user_id) or {}
                nickname = info.get("nickname") or info.get("name") or ""
                avatar = info.get("avatar", "")
                gender = info.get("gender", 0)
                remark = info.get("remark", "")
                tags = info.get("tags", [])
            except Exception as exc:
                logger.debug("营销发送前客户信息查询失败: customer=%s err=%s", customer_key, exc)

        try:
            ok = await adapter.send_text(user_id, req.content)
            if ok:
                success_count += 1
                results.append({
                    **base_result, "nickname": nickname, "status": "success"
                })
                if hasattr(storage, "save_campaign_message"):
                    try:
                        await storage.save_campaign_message(
                            user_id, req.content, nickname, avatar, gender, remark, tags,
                            adapter_name=adapter_name,
                        )
                    except Exception as exc:
                        logger.warning(
                            "营销推广写入飞书失败: customer=%s err=%s",
                            customer_key, exc,
                        )
            else:
                fail_count += 1
                results.append({
                    **base_result,
                    "nickname": nickname,
                    "status": "failed",
                    "reason": "发送失败（可能超出渠道会话窗口）",
                })
        except Exception as exc:
            fail_count += 1
            results.append({
                **base_result,
                "nickname": nickname,
                "status": "failed",
                "reason": str(exc),
            })

        if req.interval_sec > 0 and index < len(req.user_ids) - 1:
            await asyncio.sleep(req.interval_sec)

    logger.info(
        "营销推广群发完成: 总计%d 成功%d 跳过%d 失败%d",
        len(req.user_ids), success_count, skip_count, fail_count,
    )
    return {
        "total": len(req.user_ids),
        "success": success_count,
        "skipped": skip_count,
        "failed": fail_count,
        "results": results,
    }


# ============================================================
# 营销推广定时任务管理
# ============================================================

from admin.scheduler import (
    create_task as sched_create_task,
    list_tasks as sched_list_tasks,
    update_task as sched_update_task,
    delete_task as sched_delete_task,
    toggle_task as sched_toggle_task,
)


class TaskCreateReq(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    mode: Literal["once", "recurring"]
    content: str = Field(min_length=1, max_length=2000)
    filters: list[dict] = Field(default_factory=list, max_length=20)
    logic: Literal["AND", "OR"] = "AND"
    strategy: Literal["all", "profile"] = "all"
    schedule: dict                  # once: {datetime: "..."} / recurring: {cron: {...}}
    interval_sec: int = Field(default=2, ge=1, le=60)
    dedup_hours: int = Field(default=24, ge=0, le=720)


@router.get("/campaign/tasks")
async def list_campaign_tasks(x_admin_token: str | None = Header(None)):
    """获取所有定时任务列表。"""
    _check(x_admin_token)
    return {"tasks": sched_list_tasks()}


@router.post("/campaign/tasks")
async def create_campaign_task(req: TaskCreateReq, x_admin_token: str | None = Header(None)):
    """创建定时任务（单次或周期性）。"""
    _check(x_admin_token)
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="任务名称不能为空")
    if not req.content.strip():
        raise HTTPException(status_code=400, detail="消息内容不能为空")
    if req.mode not in ("once", "recurring"):
        raise HTTPException(status_code=400, detail="模式必须是 once 或 recurring")
    if req.mode == "once" and not req.schedule.get("datetime"):
        raise HTTPException(status_code=400, detail="单次任务需指定 datetime")
    if req.mode == "recurring" and not req.schedule.get("cron"):
        raise HTTPException(status_code=400, detail="周期任务需指定 cron")

    task = sched_create_task(
        name=req.name, mode=req.mode, content=req.content,
        filters=req.filters, logic=req.logic, strategy=req.strategy,
        schedule=req.schedule, interval_sec=req.interval_sec, dedup_hours=req.dedup_hours,
    )
    return {"ok": True, "task": task}


@router.put("/campaign/tasks/{task_id}")
async def update_campaign_task(task_id: str, req: dict = Body(...), x_admin_token: str | None = Header(None)):
    """更新定时任务。"""
    _check(x_admin_token)
    allowed = {"name", "content", "filters", "logic", "strategy", "schedule", "interval_sec", "dedup_hours", "mode"}
    unknown = set(req) - allowed
    if unknown:
        raise HTTPException(status_code=400, detail=f"不支持的字段: {', '.join(sorted(unknown))}")
    current = next((task for task in sched_list_tasks() if task.get("id") == task_id), None)
    if not current:
        raise HTTPException(status_code=404, detail="任务不存在")
    validated = TaskCreateReq.model_validate({**current, **req})
    updated = sched_update_task(task_id, validated.model_dump())
    if not updated:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True, "task": updated}


@router.delete("/campaign/tasks/{task_id}")
async def delete_campaign_task(task_id: str, x_admin_token: str | None = Header(None)):
    """删除定时任务。"""
    _check(x_admin_token)
    ok = sched_delete_task(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@router.post("/campaign/tasks/{task_id}/toggle")
async def toggle_campaign_task(task_id: str, req: dict = Body(...), x_admin_token: str | None = Header(None)):
    """启用/禁用定时任务。"""
    _check(x_admin_token)
    enabled = req.get("enabled", True)
    updated = sched_toggle_task(task_id, enabled)
    if not updated:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True, "task": updated}


# 服务端记录的"最后已读时间"（customer_key → timestamp），用于红点判断
_LAST_READ: dict[str, int] = {}


@router.post("/customers/{customer_key:path}/read")
async def mark_customer_read(customer_key: str, x_admin_token: str | None = Header(None)):
    """按渠道客户标识标记已读。"""
    _check(x_admin_token)
    _LAST_READ[customer_key] = int(time.time() * 1000)
    return {"ok": True}


@router.get("/unread-count")
async def get_unread_count(x_admin_token: str | None = Header(None)):
    """获取有新消息的客户数量（红点用）。
    逻辑：对比飞书表最新记录时间与服务端记录的最后已读时间。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    store = build_app_context()["storage"]
    customers = await store.list_customers(page_size=100, max_pages=2)
    unread_count = 0
    unread_customers = []
    for customer in customers:
        customer_key = customer.get("customer_key") or make_customer_key(
            customer.get("adapter_name", "official_kf"), customer.get("user_id", "")
        )
        last_msg_time = customer.get("last_time", 0) or 0
        last_read = _LAST_READ.get(customer_key, 0)
        if last_msg_time > last_read:
            unread_count += 1
            unread_customers.append(customer_key)
    return {"unread_count": unread_count, "unread_customers": unread_customers}


# ============================================================
# 健康监控联动 API（供驾驶舱读取监控状态与告警历史）
# ============================================================

import subprocess

_MON_STATUS_FILE = "/home/ubuntu/kf-service/logs/monitor_status.json"
_MON_ALERTS_FILE = "/home/ubuntu/kf-service/logs/monitor_alerts.jsonl"
_MON_LOG_FILE = "/home/ubuntu/kf-service/logs/monitor.log"


@router.get("/monitor/status")
async def get_monitor_status(x_admin_token: str | None = Header(None)):
    """获取监控脚本最新一次检查的结构化状态。
    返回: {last_check, status, health, uptime_since, restarts_today}"""
    _check(x_admin_token)
    try:
        data = json.loads(Path(_MON_STATUS_FILE).read_text(encoding="utf-8"))
        return data
    except FileNotFoundError:
        return {"last_check": None, "status": "unknown", "message": "监控状态文件不存在，监控可能未启动"}
    except Exception as e:
        return {"last_check": None, "status": "error", "message": str(e)}


@router.get("/monitor/alerts")
async def get_monitor_alerts(x_admin_token: str | None = Header(None)):
    """获取最近的告警事件列表（JSONL → JSON 数组）。
    查询参数: limit (默认20, 最大50)"""
    _check(x_admin_token)
    limit = 20  # 默认返回最近20条
    try:
        lines = Path(_MON_ALERTS_FILE).read_text(encoding="utf-8").strip().split("\n")
        alerts = []
        for line in reversed(lines):  # 从最新开始
            if line.strip():
                try:
                    alerts.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            if len(alerts) >= limit:
                break
        return {"alerts": alerts, "total": len(lines) if lines[0] else 0}
    except FileNotFoundError:
        return {"alerts": [], "total": 0}
    except Exception as e:
        return {"alerts": [], "total": 0, "error": str(e)}


@router.get("/monitor/log")
async def get_monitor_log(x_admin_token: str | None = Header(None)):
    """获取最近 N 行监控日志（纯文本，供调试用）。
    查询参数: lines (默认50)"""
    _check(x_admin_token)
    n = 50
    try:
        result = subprocess.run(
            ["tail", "-n", str(n), _MON_LOG_FILE],
            capture_output=True, text=True, timeout=5
        )
        return {"log": result.stdout}
    except Exception as e:
        return {"log": "", "error": str(e)}