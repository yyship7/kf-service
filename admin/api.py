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

鉴权用极简方案：登录口令正确则签发一个进程内 token（内存集合），
够 demo/小规模用。生产要更强可换 JWT，但当前不过度设计。
"""
from __future__ import annotations

import secrets
from typing import Set

from fastapi import APIRouter, Header, HTTPException, Body
from pydantic import BaseModel

from admin.config_store import load_config, update_section, save_config
from admin import kb_store

router = APIRouter(prefix="/admin/api")

# 进程内有效 token（重启即失效，够用）
_valid_tokens: Set[str] = set()


def _check(token: str | None):
    if not token or token not in _valid_tokens:
        raise HTTPException(status_code=401, detail="未授权，请先登录")


class LoginReq(BaseModel):
    password: str


@router.post("/login")
async def login(req: LoginReq):
    cfg = load_config()
    if req.password != cfg.get("admin_password"):
        raise HTTPException(status_code=403, detail="口令错误")
    tok = secrets.token_urlsafe(24)
    _valid_tokens.add(tok)
    return {"token": tok}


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
    extra_persona: str | None = None


@router.put("/agent")
async def put_agent(cfg: AgentCfg, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    vals = {k: v for k, v in cfg.dict().items() if v is not None}
    update_section("agent", vals)
    return {"ok": True}


class HandoffCfg(BaseModel):
    enabled: bool | None = None
    contact_type: str | None = None
    contact_value: str | None = None
    trigger_keywords: list[str] | None = None
    reply_template: str | None = None


@router.put("/handoff")
async def put_handoff(cfg: HandoffCfg, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    vals = {k: v for k, v in cfg.dict().items() if v is not None}
    update_section("handoff", vals)
    return {"ok": True}


class PasswordReq(BaseModel):
    new_password: str


@router.put("/password")
async def change_password(req: PasswordReq, x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="口令至少6位")
    save_config({"admin_password": req.new_password})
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


@router.get("/records")
async def get_records(x_admin_token: str | None = Header(None)):
    _check(x_admin_token)
    from adapters.storage.bitable_cs import BitableCSStorage
    store = BitableCSStorage()
    rows = await store.list_records(page_size=100)
    return {"records": rows}
