"""webhook_kf.py — 微信客服 webhook 接收服务（官方客服接入入口）。

流程：
  GET  /wechat-kf  → 微信 URL 验证，校验签名+解密 echostr 原样返回
  POST /wechat-kf  → 收到 kf_msg_or_event 事件 → 解密拿 token
                   → 调 adapter.fetch_new_messages 拉真实消息
                   → 每条过主干(agent出回复+打标 → 写飞书 → send_msg回发)

本地运行：
  1) 填好 .env 的 WEIXIN_KF_SECRET / WEIXIN_CALLBACK_TOKEN / WEIXIN_CALLBACK_AESKEY
  2) 启动: .venv/bin/uvicorn webhook_kf:app --host 0.0.0.0 --port 7860
  3) 另开终端起隧道: cloudflared tunnel --url http://localhost:7860
  4) 把隧道URL+/wechat-kf 填进微信客服后台「回调配置」

改进：
    - 装配逻辑抽到 app_factory.build_app()，main_kf 和本文件共用。
    - POST callback 每条消息 try-catch，单条异常不影响后续。
    - /health 深度探测：检查 LLM key、飞书 token、微信 token。
    - app shutdown 时关闭 adapter/storage 的 HTTP 客户端。
    - 用 logging 替代 print。
"""
from __future__ import annotations

import os
import asyncio
import xml.etree.ElementTree as ET

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse
from fastapi.responses import Response as RawResponse
from dotenv import load_dotenv

from core.logger import setup_logging, get_logger

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
setup_logging()

logger = get_logger(__name__)

from app_factory import build_app_context
from admin.config_store import load_config
from adapters.platform.wecom_crypto import WeComCrypto
from core.message_service import ReliableMessageService

app = FastAPI()

# 统一装配（与 main_kf 共用）
ctx = build_app_context()
_adapter = ctx["adapter"]
_agent = ctx["agent"]
_storage = ctx["storage"]
_adapters = ctx.get("adapters", {"official_kf": _adapter})
_message_service = ReliableMessageService(_agent, _storage, _adapters)

_crypto = WeComCrypto(
    token=os.getenv("WEIXIN_CALLBACK_TOKEN", ""),
    aes_key=os.getenv("WEIXIN_CALLBACK_AESKEY", ""),
    corp_id=os.getenv("WEIXIN_CORP_ID", ""),
)

# 企业微信客服（多场景）加解密实例
_wecom_kf_crypto = None
if "wecom_kf" in _adapters:
    _wecom_aes = os.getenv("WECOM_KF_CALLBACK_AESKEY", "").strip()
    _wecom_tok = os.getenv("WECOM_KF_CALLBACK_TOKEN", "").strip()
    if _wecom_aes and _wecom_tok and len(_wecom_aes) >= 43:
        _wecom_kf_crypto = WeComCrypto(
            token=_wecom_tok,
            aes_key=_wecom_aes,
            corp_id=os.getenv("WECOM_KF_CORP_ID", "").strip() or os.getenv("WEIXIN_CORP_ID", ""),
        )

# 微信小店客服加解密实例
_wx_shop_crypto = None
if "wx_shop_kf" in _adapters:
    _shop_aes = os.getenv("WX_SHOP_CALLBACK_AESKEY", "").strip()
    _shop_tok = os.getenv("WX_SHOP_CALLBACK_TOKEN", "").strip()
    if _shop_aes and _shop_tok and len(_shop_aes) >= 43:
        _wx_shop_crypto = WeComCrypto(
            token=_shop_tok,
            aes_key=_shop_aes,
            corp_id=os.getenv("WX_SHOP_APPID", "").strip(),
        )

from admin.api import router as admin_router, stop_campaign_jobs
app.include_router(admin_router)

from admin.scheduler import start_scheduler, stop_scheduler


@app.on_event("startup")
async def startup():
    """服务启动时初始化后台任务。"""
    await start_scheduler()
    await _message_service.start()
    logger.info("webhook 服务已启动，后台调度器已就绪")


@app.get("/wechat-kf")
async def verify(msg_signature: str, timestamp: str, nonce: str, echostr: str):
    """微信回调 URL 验证。"""
    plain = _crypto.verify_url(msg_signature, timestamp, nonce, echostr)
    if plain is None:
        return Response(content="signature error", status_code=403)
    return Response(content=plain)  # 原样返回解密后的明文


@app.post("/wechat-kf")
async def callback(request: Request, msg_signature: str, timestamp: str, nonce: str):
    """验签、拉取并持久入队后立即响应，业务处理由后台消费者完成。"""
    body = await request.body()
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return Response(content="invalid xml", status_code=400)
    encrypt = root.findtext("Encrypt")
    plain = _crypto.decrypt_msg(msg_signature, timestamp, nonce, encrypt)
    if plain is None:
        return Response(content="signature error", status_code=403)

    try:
        evt = ET.fromstring(plain)
    except ET.ParseError:
        return Response(content="invalid xml", status_code=400)
    cb_token = evt.findtext("Token") or ""

    # 拉取新消息并逐条处理
    _message_service.enqueue_callback("official_kf", cb_token)
    return Response(content="success")  # 微信要求快速返回


# ============================================================
# 共享消息处理函数（official_kf / wecom_kf / wx_shop_kf 共用）
# ============================================================

def _process_messages(msgs, adapter_name: str) -> int:
    """统一持久入队入口。"""
    return _message_service.enqueue(msgs, adapter_name)


# ============================================================
# 企业微信客服回调路由（覆盖小店/视频号/小程序/外部网页）
# ============================================================

@app.get("/wecom-kf")
async def wecom_kf_verify(msg_signature: str, timestamp: str, nonce: str, echostr: str):
    """企业微信客服回调 URL 验证。"""
    if _wecom_kf_crypto is None:
        return Response(content="wecom_kf adapter not configured", status_code=503)
    plain = _wecom_kf_crypto.verify_url(msg_signature, timestamp, nonce, echostr)
    if plain is None:
        return Response(content="signature error", status_code=403)
    return Response(content=plain)


@app.post("/wecom-kf")
async def wecom_kf_callback(request: Request, msg_signature: str, timestamp: str, nonce: str):
    """企业微信客服消息回调：解密 → 拉取消息 → 处理 → 回复。"""
    if _wecom_kf_crypto is None:
        return Response(content="wecom_kf adapter not configured", status_code=503)

    body = await request.body()
    root = ET.fromstring(body)
    encrypt = root.findtext("Encrypt")
    plain = _wecom_kf_crypto.decrypt_msg(msg_signature, timestamp, nonce, encrypt)
    if plain is None:
        return Response(content="signature error", status_code=403)

    evt = ET.fromstring(plain)
    cb_token = evt.findtext("Token") or ""

    adapter = _adapters.get("wecom_kf")
    if adapter is None:
        return Response(content="wecom_kf adapter not found", status_code=503)

    _message_service.enqueue_callback("wecom_kf", cb_token)
    return Response(content="success")


# ============================================================
# 微信小店客服回调路由
# ============================================================

@app.get("/wx-shop-kf")
async def wx_shop_kf_verify(msg_signature: str, timestamp: str, nonce: str, echostr: str):
    """微信小店客服回调 URL 验证。"""
    if _wx_shop_crypto is None:
        return Response(content="wx_shop_kf adapter not configured", status_code=503)
    plain = _wx_shop_crypto.verify_url(msg_signature, timestamp, nonce, echostr)
    if plain is None:
        return Response(content="signature error", status_code=403)
    return Response(content=plain)


@app.post("/wx-shop-kf")
async def wx_shop_kf_callback(request: Request, msg_signature: str, timestamp: str, nonce: str):
    """微信小店客服消息回调：解密 → 解析消息 → 处理 → 回复。
    
    与 official_kf / wecom_kf 不同：小店客服回调直接包含消息内容，
    不需要二次调用 sync_msg 拉取。解密后的 XML 即为完整消息。"""
    if _wx_shop_crypto is None:
        return Response(content="wx_shop_kf adapter not configured", status_code=503)

    body = await request.body()
    root = ET.fromstring(body)
    encrypt = root.findtext("Encrypt")
    plain = _wx_shop_crypto.decrypt_msg(msg_signature, timestamp, nonce, encrypt)
    if plain is None:
        return Response(content="signature error", status_code=403)

    adapter = _adapters.get("wx_shop_kf")
    if adapter is None:
        return Response(content="wx_shop_kf adapter not found", status_code=503)

    # 小店客服：直接从回调 XML 解析消息内容
    msgs = adapter.parse_callback_xml(plain)
    _process_messages(msgs, "wx_shop_kf")
    return Response(content="success")


@app.get("/health")
async def health():
    """深度健康检查：探测各依赖项连通性。"""
    checks = {"status": "ok"}

    # LLM 配置：区分“所选模型可用”和“只能依赖备用模型”
    from agent.impl import MODEL_REGISTRY
    agent_cfg = (load_config().get("agent") or {})
    selected_model = agent_cfg.get("model") or "deepseek-chat"
    available_models = [name for name, info in MODEL_REGISTRY.items() if info.get("api_key")]
    checks["llm_model"] = selected_model
    if MODEL_REGISTRY.get(selected_model, {}).get("api_key"):
        checks["llm"] = "ok"
        checks["llm_active_model"] = selected_model
    elif available_models:
        checks["llm"] = "fallback"
        checks["llm_active_model"] = available_models[0]
        checks["status"] = "degraded"
    else:
        checks["llm"] = "missing_key"
        checks["llm_active_model"] = None
        checks["status"] = "degraded"

    # 飞书 token 有效性
    if hasattr(_storage, "check_health"):
        checks["feishu"] = "ok" if await _storage.check_health() else "error"
    else:
        checks["feishu"] = "skipped"

    # 逐一探测所有已启用客服渠道，避免主渠道正常掩盖次渠道故障
    async def check_channel(name: str, adapter):
        try:
            await asyncio.wait_for(adapter.get_access_token(), timeout=8.0)
            return name, "ok"
        except Exception as exc:
            logger.warning("渠道健康检查失败: adapter=%s err=%s", name, exc)
            return name, "error"

    channel_results = await asyncio.gather(*(
        check_channel(name, adapter) for name, adapter in _adapters.items()
    ))
    active_statuses = dict(channel_results)
    labels = {
        "official_account": "公众号客服",
        "official_kf": "企业微信客服",
        "wecom_kf": "企业微信客服（附加通道）",
        "wx_shop_kf": "微信小店客服",
    }
    display_names = ["official_account", "official_kf"]
    if "wecom_kf" in active_statuses:
        display_names.append("wecom_kf")
    display_names.append("wx_shop_kf")
    display_names.extend(
        name for name in active_statuses if name not in display_names
    )
    checks["channels"] = {
        name: {
            "status": active_statuses.get(name, "not_configured"),
            "label": labels.get(name, name),
            "enabled": name in active_statuses,
        }
        for name in display_names
    }
    if not channel_results:
        checks["wechat"] = "not_configured"
    elif all(status == "ok" for _, status in channel_results):
        checks["wechat"] = "ok"
    else:
        checks["wechat"] = "error"

    # 只有关键依赖或已启用渠道异常才整体 degraded；未接入渠道是正常状态
    if checks.get("feishu") == "error" or checks.get("wechat") == "error":
        checks["status"] = "degraded"
    return checks


@app.get("/admin")
async def admin_page():
    """管理后台页面（单页）。添加防缓存头避免浏览器缓存旧版。"""
    path = os.path.join(os.path.dirname(__file__), "admin", "index.html")
    with open(path, "rb") as f:
        content = f.read()
    return RawResponse(
        content=content,
        media_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"},
    )


@app.on_event("shutdown")
async def shutdown():
    """关闭各 adapter 的 HTTP 客户端，释放连接池。"""
    await _message_service.stop()
    await stop_campaign_jobs()
    # 停止营销推广定时调度器
    await stop_scheduler()
    # 关闭所有已注册的适配器
    for name, adp in _adapters.items():
        if hasattr(adp, "close"):
            await adp.close()
            logger.info("已关闭适配器: %s", name)
    if hasattr(_storage, "close"):
        await _storage.close()
    logger.info("webhook 服务已关闭，HTTP 客户端已释放")