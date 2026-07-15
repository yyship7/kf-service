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
from pathlib import Path
from typing import Set

from fastapi import APIRouter, Header, HTTPException, Body, UploadFile, File
from pydantic import BaseModel

from admin.config_store import load_config, update_section, save_config, is_default_password
from admin import kb_store
from core.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/api")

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
    model: str | None = None
    temperature: float | None = None
    system_prompt: str | None = None
    extra_persona: str | None = None
    web_search_enabled: bool | None = None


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


class HumanReplyReq(BaseModel):
    user_id: str        # 客户 external_userid
    content: str        # 人工输入的回复内容


@router.post("/human-reply")
async def human_reply(req: HumanReplyReq, x_admin_token: str | None = Header(None)):
    """人工通过管理后台直接向客户发送消息（干预用）。
    调用微信客服 send_msg 接口发送，同时写入飞书多维表格留痕。"""
    _check(x_admin_token)
    from app_factory import build_app_context
    ctx = build_app_context()
    adapter = ctx["adapter"]
    storage = ctx["storage"]
    if not hasattr(adapter, "send_text"):
        raise HTTPException(status_code=500, detail="当前平台不支持人工直发消息")
    ok = await adapter.send_text(req.user_id, req.content)
    if not ok:
        raise HTTPException(status_code=500, detail="发送失败，请检查微信客服API")
    # 查询客户完整信息用于飞书记录
    nickname = ""
    avatar = ""
    gender = 0
    remark = ""
    tags = []
    if hasattr(adapter, "get_full_customer_info"):
        try:
            info = await adapter.get_full_customer_info(req.user_id)
            nickname = info.get("nickname", "")
            avatar = info.get("avatar", "")
            gender = info.get("gender", 0)
            remark = info.get("remark", "")
            tags = info.get("tags", [])
        except Exception:
            pass
    elif hasattr(adapter, "get_customer_info"):
        try:
            info = await adapter.get_customer_info(req.user_id)
            nickname = info.get("nickname", "")
            avatar = info.get("avatar", "")
            gender = info.get("gender", 0)
        except Exception:
            pass
    # 写入飞书多维表格，留痕便于后续跟进复盘
    feishu_ok = False
    if hasattr(storage, "save_human_reply"):
        try:
            feishu_ok = await storage.save_human_reply(
                req.user_id, req.content, nickname, avatar, gender, remark, tags)
        except Exception as e:
            logger.warning("人工回复写入飞书失败: %s", e)
    logger.info("人工干预回复: user=%s feishu=%s content=%s",
                req.user_id, feishu_ok, req.content[:30])
    return {"ok": True, "feishu_saved": feishu_ok}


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
    result = kb_store.save_upload(file.filename or "upload.md", data)
    logger.info("知识库文件已上传: %s (%d bytes)", result["name"], result["size"])
    return result


@router.get("/records")
async def get_records(x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    from adapters.storage.bitable_cs import BitableCSStorage
    store = BitableCSStorage()
    rows = await store.list_records(page_size=100)
    return {"records": rows}


@router.get("/customers")
async def get_customers(x_admin_token: str | None = Header(None)):
    """客户卡片列表：按客户分组，每个客户含消息历史。
    用于管理后台"客户"tab 的卡片展示。"""
    _check(x_admin_token)
    from adapters.storage.bitable_cs import BitableCSStorage
    store = BitableCSStorage()
    customers = await store.list_customers(page_size=500, max_pages=5)
    return {"customers": customers}


# 服务端记录的"最后已读时间"（user_id → timestamp），用于红点判断
_LAST_READ: dict[str, int] = {}


@router.post("/customers/{user_id}/read")
async def mark_customer_read(user_id: str, x_admin_token: str | None = Header(None)):
    """标记某客户的消息为已读（清除红点）。"""
    _check(x_admin_token)
    _LAST_READ[user_id] = int(time.time() * 1000)
    return {"ok": True}


@router.get("/unread-count")
async def get_unread_count(x_admin_token: str | None = Header(None)):
    """获取有新消息的客户数量（红点用）。
    逻辑：对比飞书表最新记录时间与服务端记录的最后已读时间。"""
    _check(x_admin_token)
    from adapters.storage.bitable_cs import BitableCSStorage
    store = BitableCSStorage()
    customers = await store.list_customers(page_size=100, max_pages=2)
    unread_count = 0
    unread_customers = []
    for c in customers:
        uid = c["user_id"]
        last_msg_time = c.get("last_time", 0) or 0
        last_read = _LAST_READ.get(uid, 0)
        if last_msg_time > last_read:
            unread_count += 1
            unread_customers.append(uid)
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