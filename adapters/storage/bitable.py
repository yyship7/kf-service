"""adapters.storage.bitable — 飞书多维表格存储实现（M1 接真实凭据）。

流程：app_id + app_secret → tenant_access_token → 调 Bitable OpenAPI 新增记录。
纯后端两步，不走 OAuth 页面跳转。凭据从环境变量读，勿硬编码。
本层不 import 任何平台(微信)SDK（RULE-1）——飞书是存储，不是消息平台。

M0 阶段仅占位；M1 填充真实 HTTP 调用。
"""
from __future__ import annotations

import os
import time
from typing import List, Optional

import httpx

from core.models import Conversation, MessageRecord, UserRecord

_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
_RECORD_URL = ("https://open.feishu.cn/open-apis/bitable/v1/apps/"
               "{app_token}/tables/{table_id}/records")


class BitableStorage:
    def __init__(self):
        self.app_id = os.getenv("FEISHU_APP_ID", "")
        self.app_secret = os.getenv("FEISHU_APP_SECRET", "")
        self.app_token = os.getenv("FEISHU_BITABLE_APP_TOKEN", "")
        self.tbl_conv = os.getenv("FEISHU_TABLE_CONVERSATIONS", "")
        self.tbl_msg = os.getenv("FEISHU_TABLE_MESSAGES", "")
        self.tbl_user = os.getenv("FEISHU_TABLE_USERS", "")
        self._token: Optional[str] = None
        self._token_exp: float = 0

    async def _get_token(self) -> str:
        if self._token and time.time() < self._token_exp:
            return self._token
        async with httpx.AsyncClient() as client:
            r = await client.post(_TOKEN_URL, json={
                "app_id": self.app_id, "app_secret": self.app_secret})
            data = r.json()
            self._token = data["tenant_access_token"]
            self._token_exp = time.time() + data.get("expire", 7200) - 60
            return self._token

    async def _add_record(self, table_id: str, fields: dict) -> None:
        token = await self._get_token()
        url = _RECORD_URL.format(app_token=self.app_token, table_id=table_id)
        async with httpx.AsyncClient() as client:
            await client.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={"fields": fields},
            )

    async def save_conversation(self, c: Conversation) -> None:
        await self._add_record(self.tbl_conv, {
            "session_id": c.session_id, "user_id": c.user_id,
            "platform": c.platform.value, "intent": c.intent or "",
            "status": c.status.value,
        })

    async def save_message(self, m: MessageRecord) -> None:
        await self._add_record(self.tbl_msg, {
            "msg_id": m.msg_id, "session_id": m.session_id,
            "direction": m.direction.value, "msg_type": m.msg_type.value,
            "content": m.content, "latency_ms": m.latency_ms or 0,
        })

    async def upsert_user(self, u: UserRecord) -> None:
        await self._add_record(self.tbl_user, {
            "user_id": u.user_id, "platform_openid": u.platform_openid,
        })

    async def get_session_history(self, session_id: str) -> List[MessageRecord]:
        # M1 补：按 session_id 查询记录。M0 先返回空。
        return []
