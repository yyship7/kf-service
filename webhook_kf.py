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

app = FastAPI()

# 统一装配（与 main_kf 共用）
ctx = build_app_context()
_adapter = ctx["adapter"]
_agent = ctx["agent"]
_storage = ctx["storage"]
_adapters = ctx.get("adapters", {"official_kf": _adapter})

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

from admin.api import router as admin_router
app.include_router(admin_router)

from admin.scheduler import start_scheduler, stop_scheduler


@app.on_event("startup")
async def startup():
    """服务启动时初始化后台任务。"""
    await start_scheduler()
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
    """收到新消息事件 → 拉取 → 处理 → 回复。
    每条消息 try-catch，单条异常不影响后续消息处理。"""
    body = await request.body()
    root = ET.fromstring(body)
    encrypt = root.findtext("Encrypt")
    plain = _crypto.decrypt_msg(msg_signature, timestamp, nonce, encrypt)
    if plain is None:
        return Response(content="signature error", status_code=403)

    # 事件里带的 token，用于 sync_msg 免频率限制
    evt = ET.fromstring(plain)
    cb_token = evt.findtext("Token") or ""

    # 拉取新消息并逐条处理
    try:
        msgs = await _adapter.fetch_new_messages(cb_token)
    except Exception as e:
        logger.error("拉取消息失败: %s", e)
        return Response(content="success")  # 快速返回，微信会重试

    for msg in msgs:
        try:
            # 异步预加载客户画像（从飞书拉取历史标签，注入到 msg 供 LLM 个性化回复）
            if hasattr(_storage, "get_customer_profile"):
                try:
                    profile = await _storage.get_customer_profile(msg.user_id)
                    if profile:
                        msg.customer_profile = profile
                except Exception as e:
                    logger.debug("加载客户画像失败(非致命): user=%s err=%s", msg.user_id, e)

            reply = await _agent.handle(msg)

            # 先发送回复给用户（核心路径，不阻塞）
            res = await _adapter.send(reply)

            # 以下操作全部异步后台执行，不阻塞用户收到回复
            async def _post_process(msg, reply, res):
                """后台任务：写飞书 + 转人工 + 通知 + 升级服务"""
                try:
                    # 写飞书（打标 + 画像存储）
                    await _storage.save_qa(msg, reply)
                except Exception as e:
                    logger.error("飞书写入失败(后台): user=%s err=%s", msg.user_id, e)

                cfg = load_config()
                ho = cfg.get("handoff", {}) or {}

                # 转人工
                if reply.need_human and ho.get("auto_transfer") and hasattr(_adapter, "transfer_to_human"):
                    transferred = await _adapter.transfer_to_human(msg.user_id)
                    logger.info("转人工结果: user=%s ok=%s", msg.user_id, transferred)

                # 通知人工
                if ho.get("auto_notify") and ho.get("notify_webhook") and hasattr(_adapter, "notify_human"):
                    await _adapter.notify_human(msg, reply, ho["notify_webhook"])

                # 升级服务
                upg = cfg.get("upgrade", {}) or {}
                if upg.get("enabled") and hasattr(_adapter, "upgrade_service"):
                    should_upgrade = False
                    mode = upg.get("mode", "auto")
                    if mode == "auto":
                        if upg.get("auto_intent") and reply.meta.intent == "咨询价格":
                            should_upgrade = True
                    elif mode == "keyword":
                        keywords = upg.get("trigger_keywords", [])
                        if any(kw in msg.content for kw in keywords):
                            should_upgrade = True
                    if should_upgrade:
                        upgrade_ok = await _adapter.upgrade_service(
                            external_userid=msg.user_id,
                            userid=upg.get("upgrade_userid", ""),
                            type=upg.get("upgrade_type", "member"),
                            group_chat_id=upg.get("upgrade_group_chat_id", ""),
                        )
                        logger.info("升级服务触发: user=%s ok=%s mode=%s",
                                    msg.user_id, upgrade_ok, mode)
                        if upgrade_ok and upg.get("upgrade_message"):
                            await _adapter.send_text(msg.user_id, upg["upgrade_message"])

            # 启动后台任务，不 await
            asyncio.create_task(_post_process(msg, reply, res))

            logger.info("KF %s: %s → 回复%s 意图=%s 转人工=%s",
                        msg.user_id, msg.content[:20],
                        '✅' if res.ok else '❌',
                        reply.meta.intent, reply.need_human)
        except Exception as e:
            logger.error("处理消息失败 msg_id=%s user=%s: %s",
                         msg.msg_id, msg.user_id, e, exc_info=True)
            # 不中断，继续处理下一条

    return Response(content="success")  # 微信要求快速返回


# ============================================================
# 共享消息处理函数（official_kf / wecom_kf / wx_shop_kf 共用）
# ============================================================

async def _process_messages(msgs, adapter):
    """统一的批量消息处理：画像加载 → AI回复 → 发送 → 后台写飞书+转人工+通知。
    可被任意适配器的回调路由复用。"""
    for msg in msgs:
        try:
            if hasattr(_storage, "get_customer_profile"):
                try:
                    profile = await _storage.get_customer_profile(msg.user_id)
                    if profile:
                        msg.customer_profile = profile
                except Exception as e:
                    logger.debug("加载客户画像失败(非致命): user=%s err=%s", msg.user_id, e)

            reply = await _agent.handle(msg)
            res = await adapter.send(reply)

            async def _post_process(msg, reply, res, adapter):
                try:
                    await _storage.save_qa(msg, reply)
                except Exception as e:
                    logger.error("飞书写入失败(后台): user=%s err=%s", msg.user_id, e)

                cfg = load_config()
                ho = cfg.get("handoff", {}) or {}

                if reply.need_human and ho.get("auto_transfer") and hasattr(adapter, "transfer_to_human"):
                    transferred = await adapter.transfer_to_human(msg.user_id)
                    logger.info("转人工结果: user=%s ok=%s", msg.user_id, transferred)

                if ho.get("auto_notify") and ho.get("notify_webhook") and hasattr(adapter, "notify_human"):
                    await adapter.notify_human(msg, reply, ho["notify_webhook"])

                upg = cfg.get("upgrade", {}) or {}
                if upg.get("enabled") and hasattr(adapter, "upgrade_service"):
                    should_upgrade = False
                    mode = upg.get("mode", "auto")
                    if mode == "auto":
                        if upg.get("auto_intent") and reply.meta.intent == "咨询价格":
                            should_upgrade = True
                    elif mode == "keyword":
                        keywords = upg.get("trigger_keywords", [])
                        if any(kw in msg.content for kw in keywords):
                            should_upgrade = True
                    if should_upgrade:
                        upgrade_ok = await adapter.upgrade_service(
                            external_userid=msg.user_id,
                            userid=upg.get("upgrade_userid", ""),
                            type=upg.get("upgrade_type", "member"),
                            group_chat_id=upg.get("upgrade_group_chat_id", ""),
                        )
                        if upgrade_ok and upg.get("upgrade_message"):
                            await adapter.send_text(msg.user_id, upg["upgrade_message"])

            asyncio.create_task(_post_process(msg, reply, res, adapter))

            logger.info("KF %s: %s → 回复%s 意图=%s 转人工=%s",
                        msg.user_id, msg.content[:20],
                        '✅' if res.ok else '❌',
                        reply.meta.intent, reply.need_human)
        except Exception as e:
            logger.error("处理消息失败 msg_id=%s user=%s: %s",
                         msg.msg_id, msg.user_id, e, exc_info=True)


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

    try:
        msgs = await adapter.fetch_new_messages(cb_token)
    except Exception as e:
        logger.error("wecom_kf 拉取消息失败: %s", e)
        return Response(content="success")

    await _process_messages(msgs, adapter)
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
    await _process_messages(msgs, adapter)
    return Response(content="success")


@app.get("/health")
async def health():
    """深度健康检查：探测各依赖项连通性。"""
    checks = {"status": "ok"}

    # LLM key 是否配置（检查模型注册表中是否有任一模型配了 key）
    from agent.impl import MODEL_REGISTRY
    has_key = any(m.get("api_key") for m in MODEL_REGISTRY.values())
    checks["llm"] = "ok" if has_key else "missing_key"

    # 飞书 token 有效性
    if hasattr(_storage, "check_health"):
        checks["feishu"] = "ok" if await _storage.check_health() else "error"
    else:
        checks["feishu"] = "skipped"

    # 微信 token 有效性
    try:
        await _adapter.get_access_token()
        checks["wechat"] = "ok"
    except Exception:
        checks["wechat"] = "error"

    # 任一关键依赖异常则整体 degraded
    if any(v == "error" for v in checks.values()):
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