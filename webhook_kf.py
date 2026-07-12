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
"""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

from adapters.platform.official_kf import OfficialKfAdapter
from adapters.platform.wecom_crypto import WeComCrypto
from agent.impl import SelfHostedAgent
from adapters.storage.bitable_cs import BitableCSStorage
from admin.api import router as admin_router

app = FastAPI()
app.include_router(admin_router)

_adapter = OfficialKfAdapter()
_agent = SelfHostedAgent()
_storage = BitableCSStorage()
_crypto = WeComCrypto(
    token=os.getenv("WEIXIN_CALLBACK_TOKEN", ""),
    aes_key=os.getenv("WEIXIN_CALLBACK_AESKEY", ""),
    corp_id=os.getenv("WEIXIN_CORP_ID", ""),
)


@app.get("/wechat-kf")
async def verify(msg_signature: str, timestamp: str, nonce: str, echostr: str):
    """微信回调 URL 验证。"""
    plain = _crypto.verify_url(msg_signature, timestamp, nonce, echostr)
    if plain is None:
        return Response(content="signature error", status_code=403)
    return Response(content=plain)  # 原样返回解密后的明文


@app.post("/wechat-kf")
async def callback(request: Request, msg_signature: str, timestamp: str, nonce: str):
    """收到新消息事件 → 拉取 → 处理 → 回复。"""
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
    msgs = await _adapter.fetch_new_messages(cb_token)
    for msg in msgs:
        reply = await _agent.handle(msg)
        await _storage.save_qa(msg, reply)
        res = await _adapter.send(reply)
        print(f"[KF] {msg.user_id}: {msg.content[:20]} → 回复{'✅' if res.ok else '❌'} "
              f"意图={reply.meta.intent} 转人工={reply.need_human}")

    return Response(content="success")  # 微信要求快速返回


@app.get("/health")
async def health():
    return {"status": "ok", "kfid": _adapter.open_kfid}


@app.get("/admin")
async def admin_page():
    """管理后台页面（单页）。"""
    return FileResponse(os.path.join(os.path.dirname(__file__), "admin", "index.html"))
