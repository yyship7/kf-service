"""adapters.storage.bitable_cs — 适配"一问一答一行"的飞书客服表。

适配用户在飞书里已设计好的表结构（一行 = 一次问答 + 标签）：
  时间 / 用户ID / 用户问题 / AI回复 / 意图标签 / 会话总结 / 情绪风险 / 是否已处理

与通用 StorageInterface 不同，这张表是"消息对"粒度，故提供一个
save_qa() 方法：一次问答落一行。main 在 official/mock 流程里调它。

权限：应用对该表有"编辑记录"权限即可（无需建字段权限）。
凭据从环境变量读。
"""
from __future__ import annotations

import os
import time
import httpx

from core.models import StandardMessage, StandardReply

_BASE = "https://open.feishu.cn/open-apis"

# 飞书单选字段的合法选项（写入越界值会被拒，故做兜底映射）
_INTENT_OPTIONS = {"咨询价格", "投诉", "售后", "物流", "其他"}
_EMOTION_OPTIONS = {"正常", "不满", "需预警"}


def _safe_intent(v: str | None) -> str:
    return v if v in _INTENT_OPTIONS else "其他"


def _safe_emotion(v: str | None) -> str:
    return v if v in _EMOTION_OPTIONS else "正常"


class BitableCSStorage:
    def __init__(self):
        self.app_id = os.getenv("FEISHU_APP_ID", "")
        self.app_secret = os.getenv("FEISHU_APP_SECRET", "")
        self.app_token = os.getenv("FEISHU_BITABLE_APP_TOKEN", "")
        self.table_id = os.getenv("FEISHU_TABLE_CONVERSATIONS", "")
        self._token = None
        self._exp = 0.0

    async def _get_token(self) -> str:
        if self._token and time.time() < self._exp:
            return self._token
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{_BASE}/auth/v3/tenant_access_token/internal",
                             json={"app_id": self.app_id, "app_secret": self.app_secret})
            d = r.json()
            self._token = d["tenant_access_token"]
            self._exp = time.time() + d.get("expire", 7200) - 60
            return self._token

    async def save_qa(self, msg: StandardMessage, reply: StandardReply) -> bool:
        """一次问答落一行，字段名对齐用户飞书表。返回是否成功。"""
        token = await self._get_token()
        # 飞书日期字段(type=5)要求毫秒时间戳(数字)
        fields = {
            "时间": msg.timestamp,
            "用户ID": msg.user_id,
            "用户问题": msg.content,
            "AI回复": reply.content,
            "意图标签": _safe_intent(reply.meta.intent),
            "会话总结": reply.meta.summary or "",
            "情绪风险": _safe_emotion(reply.meta.emotion_risk),
            "是否已处理": "待处理" if reply.need_human else "已处理",
        }
        url = f"{_BASE}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records"
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(url, headers={"Authorization": f"Bearer {token}"},
                             json={"fields": fields})
            d = r.json()
            if d.get("code") != 0:
                print(f"  [飞书写入失败] code={d.get('code')} msg={d.get('msg')}")
                return False
            return True

    async def list_records(self, page_size: int = 50) -> list[dict]:
        """读交互记录供管理页展示（按时间倒序，最新在前）。"""
        token = await self._get_token()
        url = (f"{_BASE}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}"
               f"/records?page_size={page_size}")
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
            d = r.json()
            if d.get("code") != 0:
                return []
            items = d.get("data", {}).get("items", [])

        def _txt(v):
            if isinstance(v, list):
                return "".join(x.get("text", "") for x in v if isinstance(x, dict))
            return str(v) if v is not None else ""

        rows = []
        for it in items:
            f = it.get("fields", {})
            ts = f.get("时间")
            rows.append({
                "time": ts if isinstance(ts, (int, float)) else None,
                "user_id": _txt(f.get("用户ID")),
                "question": _txt(f.get("用户问题")),
                "reply": _txt(f.get("AI回复")),
                "intent": f.get("意图标签"),
                "summary": _txt(f.get("会话总结")),
                "emotion": f.get("情绪风险"),
                "status": f.get("是否已处理"),
            })
        # 按时间倒序（None 排最后）
        rows.sort(key=lambda x: x["time"] or 0, reverse=True)
        return rows
