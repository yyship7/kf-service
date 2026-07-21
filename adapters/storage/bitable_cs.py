"""adapters.storage.bitable_cs — 适配"一问一答一行"的飞书客服表。

适配用户在飞书里已设计好的表结构（一行 = 一次问答 + 标签）：
  时间 / 用户ID / 用户问题 / AI回复 / 意图标签 / 会话总结 / 情绪风险 / 是否已处理

与通用 StorageInterface 不同，这张表是"消息对"粒度，故提供一个
save_qa() 方法：一次问答落一行。main 在 official/mock 流程里调它。

权限：应用对该表有"编辑记录"权限即可（无需建字段权限）。
凭据从环境变量读。

改进：
    - httpx.AsyncClient 在 __init__ 创建一次并复用，提供 close() 供 shutdown 调用。
    - list_records 支持 page_token 分页，不再只取前 100 条。
    - 用 logging 替代 print。
    - 渐进式降级写入：如果飞书表缺少新增的客户字段，自动移除全部缺失字段后重试，
      确保核心对话数据不会因字段缺失而丢失。字段补齐后自动恢复完整写入。
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Optional

import httpx

from core.models import StandardMessage, StandardReply
from core.logger import get_logger
from core.operations_store import PLATFORM_LABELS, make_customer_key

logger = get_logger(__name__)

_BASE = "https://open.feishu.cn/open-apis"

# 飞书单选字段的合法选项（写入越界值会被拒，故做兜底映射）
_INTENT_OPTIONS = {"咨询价格", "投诉", "售后", "物流", "其他"}
_EMOTION_OPTIONS = {"正常", "不满", "需预警"}

# 可选字段（飞书表可能尚未创建，启动后首次写入会尝试自动补齐）
_OPTIONAL_CUSTOMER_FIELDS = ["客户昵称", "客户头像", "客户性别", "客户备注", "客户标签"]
_OPERATIONAL_FIELDS = [
    "平台", "客户标识", "会话ID", "消息ID", "处理人", "接单时间", "关闭时间", "处理结果"
]
_OPERATIONAL_FIELD_TYPES = {
    "接单时间": 5,
    "关闭时间": 5,
}
_SCHEMA_RETRY_SECONDS = 300

# 客户画像字段（飞书表字段名 → ReplyMeta 属性名）
_PROFILE_FIELDS = [
    ("购买意愿", "purchase_intent"),
    ("性格倾向", "personality"),
    ("沟通偏好", "communication_pref"),
    ("产品关注点", "product_focus"),
    ("价格敏感度", "price_sensitivity"),
    ("决策阶段", "decision_stage"),
    ("服务偏好", "service_pref"),
    ("情感倾向", "sentiment"),
]


def _safe_intent(v: str | None) -> str:
    return v if v in _INTENT_OPTIONS else "其他"


def _safe_emotion(v: str | None) -> str:
    return v if v in _EMOTION_OPTIONS else "正常"


def _gender_text(g: int | None) -> str:
    """客户性别数字转文本（飞书表用文本字段存储更直观）。"""
    if g == 1:
        return "男"
    if g == 2:
        return "女"
    return "未知"


class BitableCSStorage:
    def __init__(self):
        self.app_id = os.getenv("FEISHU_APP_ID", "")
        self.app_secret = os.getenv("FEISHU_APP_SECRET", "")
        self.app_token = os.getenv("FEISHU_BITABLE_APP_TOKEN", "")
        self.table_id = os.getenv("FEISHU_TABLE_CONVERSATIONS", "")
        self._token = None
        self._exp = 0.0
        # 复用 httpx.AsyncClient
        self._http: Optional[httpx.AsyncClient] = None
        self._profile_cache: dict[str, tuple[float, dict]] = {}
        self._profile_cache_ttl = 3600
        self._schema_checked = False
        self._schema_retry_at = 0.0
        self._schema_lock = asyncio.Lock()

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
        return self._http

    async def close(self) -> None:
        """关闭 HTTP 客户端，供 app shutdown 调用。"""
        if self._http:
            await self._http.aclose()
            self._http = None

    async def _get_token(self) -> str:
        if self._token and time.time() < self._exp:
            return self._token
        c = self._get_http()
        r = await c.post(f"{_BASE}/auth/v3/tenant_access_token/internal",
                         json={"app_id": self.app_id, "app_secret": self.app_secret})
        d = r.json()
        if d.get("code") != 0:
            logger.error("飞书 tenant_access_token 获取失败: %s", d)
            raise RuntimeError(f"飞书 token 获取失败: {d}")
        self._token = d["tenant_access_token"]
        self._exp = time.time() + d.get("expire", 7200) - 60
        return self._token

    async def _ensure_operational_fields(self) -> None:
        """幂等补齐渠道与闭环字段；失败时降级并在冷却后重试。"""
        if self._schema_checked or time.monotonic() < self._schema_retry_at:
            return
        async with self._schema_lock:
            if self._schema_checked or time.monotonic() < self._schema_retry_at:
                return
            try:
                token = await self._get_token()
                url = (
                    f"{_BASE}/bitable/v1/apps/{self.app_token}"
                    f"/tables/{self.table_id}/fields"
                )
                headers = {"Authorization": f"Bearer {token}"}
                response = await self._get_http().get(url, headers=headers)
                data = response.json()
                if data.get("code") != 0:
                    raise RuntimeError(data.get("msg") or "字段列表读取失败")
                existing = {
                    item.get("field_name")
                    for item in data.get("data", {}).get("items", [])
                }
                retry_required = False
                for field_name in _OPERATIONAL_FIELDS:
                    if field_name in existing:
                        continue
                    created = await self._get_http().post(
                        url,
                        headers=headers,
                        json={
                            "field_name": field_name,
                            "type": _OPERATIONAL_FIELD_TYPES.get(field_name, 1),
                        },
                    )
                    result = created.json()
                    if result.get("code") != 0:
                        retry_required = True
                        logger.warning(
                            "飞书运营字段创建失败，继续兼容旧表并稍后重试: "
                            "field=%s code=%s msg=%s",
                            field_name,
                            result.get("code"),
                            result.get("msg"),
                        )
                if retry_required:
                    self._schema_retry_at = (
                        time.monotonic() + _SCHEMA_RETRY_SECONDS
                    )
                else:
                    self._schema_checked = True
                    self._schema_retry_at = 0.0
            except Exception as exc:
                self._schema_retry_at = time.monotonic() + _SCHEMA_RETRY_SECONDS
                logger.warning(
                    "飞书运营字段检查失败，继续兼容旧表并稍后重试: %s",
                    exc,
                )

    @staticmethod
    def _created_record_id(data: dict) -> str | None:
        record = data.get("data", {}).get("record", {})
        return record.get("record_id") or data.get("data", {}).get("record_id")

    async def _write_record(self, fields: dict, context: str = "") -> str | None:
        """写入记录并返回 record_id；缺少可选字段时自动降级。"""
        await self._ensure_operational_fields()
        token = await self._get_token()
        url = f"{_BASE}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}/records"
        c = self._get_http()
        r = await c.post(url, headers={"Authorization": f"Bearer {token}"},
                         json={"fields": fields})
        d = r.json()
        if d.get("code") == 0:
            return self._created_record_id(d) or "created"

        err_msg = d.get("msg", "")
        all_optional = (
            _OPTIONAL_CUSTOMER_FIELDS + _OPERATIONAL_FIELDS
            + [field_name for field_name, _ in _PROFILE_FIELDS]
        )
        removed = [field_name for field_name in all_optional if field_name in fields]
        if removed:
            fallback_fields = dict(fields)
            for field_name in removed:
                fallback_fields.pop(field_name, None)
            logger.warning(
                "%s写入失败(code=%s msg=%s)，移除可选字段%s后重试",
                context, d.get("code"), err_msg, removed,
            )
            r2 = await c.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={"fields": fallback_fields},
            )
            d2 = r2.json()
            if d2.get("code") == 0:
                logger.info("%s降级写入成功（缺字段）: %s", context, removed)
                return self._created_record_id(d2) or "created"
            logger.error(
                "%s降级重试仍失败 code=%s msg=%s",
                context, d2.get("code"), d2.get("msg"),
            )
        else:
            logger.error("%s写入失败 code=%s msg=%s", context, d.get("code"), err_msg)
        return None

    async def _update_record(self, record_id: str, fields: dict, context: str = "") -> bool:
        if not record_id or record_id == "created":
            return False
        token = await self._get_token()
        url = (
            f"{_BASE}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}"
            f"/records/{record_id}"
        )
        response = await self._get_http().put(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json={"fields": fields},
        )
        data = response.json()
        if data.get("code") == 0:
            return True
        logger.warning(
            "%s更新失败: record=%s code=%s msg=%s",
            context, record_id, data.get("code"), data.get("msg"),
        )
        return False

    async def save_qa(
        self, msg: StandardMessage, reply: StandardReply, adapter_name: str = "official_kf"
    ) -> str | None:
        """一次问答落一行，并返回记录ID供异步画像回写。"""
        customer_key = make_customer_key(adapter_name, msg.user_id)
        fields = {
            "时间": msg.timestamp,
            "用户ID": msg.user_id,
            "平台": adapter_name,
            "客户标识": customer_key,
            "会话ID": msg.session_id,
            "消息ID": msg.msg_id,
            "客户昵称": msg.customer_name or "",
            "客户头像": msg.customer_avatar or "",
            "客户性别": _gender_text(msg.customer_gender),
            "客户备注": msg.customer_remark or "",
            "客户标签": "、".join(msg.customer_tags) if msg.customer_tags else "",
            "用户问题": msg.content,
            "AI回复": reply.content,
            "意图标签": _safe_intent(reply.meta.intent),
            "会话总结": reply.meta.summary or "",
            "情绪风险": _safe_emotion(reply.meta.emotion_risk),
            "是否已处理": "待处理" if reply.need_human else "已处理",
        }
        for feishu_name, attr_name in _PROFILE_FIELDS:
            value = getattr(reply.meta, attr_name, None)
            if value:
                fields[feishu_name] = value
        return await self._write_record(fields, context="save_qa")

    async def update_qa_metadata(self, record_id: str, reply: StandardReply) -> bool:
        """将发送后异步生成的总结与画像回写到原问答记录。"""
        fields = {"会话总结": reply.meta.summary or ""}
        for feishu_name, attr_name in _PROFILE_FIELDS:
            value = getattr(reply.meta, attr_name, None)
            if value:
                fields[feishu_name] = value
        return await self._update_record(record_id, fields, context="异步画像")

    def get_cached_customer_profile(self, user_id: str) -> dict | None:
        """关键回复路径只读内存缓存，绝不访问飞书网络。"""
        cached = self._profile_cache.get(user_id)
        if not cached:
            return None
        cached_at, profile = cached
        if time.time() - cached_at >= self._profile_cache_ttl:
            self._profile_cache.pop(user_id, None)
            return None
        return dict(profile)

    def remember_customer_profile(self, user_id: str, reply: StandardReply) -> None:
        """用本轮模型标签更新画像缓存，供该客户后续消息即时复用。"""
        profile = {}
        for feishu_name, attr_name in _PROFILE_FIELDS:
            value = getattr(reply.meta, attr_name, None)
            if value:
                profile[feishu_name] = value
        if profile:
            self._profile_cache[user_id] = (time.time(), profile)

    async def save_human_reply(
        self, user_id: str, content: str, nickname: str = "", avatar: str = "",
        gender: int = 0, remark: str = "", tags: list | None = None,
        adapter_name: str = "official_kf", assignee: str = "后台同事",
    ) -> bool:
        """记录同事回复，并保留渠道与处理人。"""
        now_ms = int(time.time() * 1000)
        customer_key = make_customer_key(adapter_name, user_id)
        fields = {
            "时间": now_ms,
            "用户ID": user_id,
            "平台": adapter_name,
            "客户标识": customer_key,
            "处理人": assignee,
            "接单时间": now_ms,
            "关闭时间": now_ms,
            "处理结果": "已通过后台回复客户",
            "客户昵称": nickname,
            "客户头像": avatar,
            "客户性别": _gender_text(gender),
            "客户备注": remark,
            "客户标签": "、".join(tags) if tags else "",
            "用户问题": "【人工回复】",
            "AI回复": content,
            "意图标签": "其他",
            "会话总结": "同事接管并回复",
            "情绪风险": "正常",
            "是否已处理": "已处理",
        }
        record_id = await self._write_record(fields, context="人工回复")
        if record_id:
            logger.info("人工回复已写入飞书: customer=%s", customer_key)
        return bool(record_id)

    async def save_campaign_message(
        self, user_id: str, content: str, nickname: str = "", avatar: str = "",
        gender: int = 0, remark: str = "", tags: list | None = None,
        adapter_name: str = "official_kf",
    ) -> bool:
        """营销消息落库并保留实际发送渠道。"""
        customer_key = make_customer_key(adapter_name, user_id)
        fields = {
            "时间": int(time.time() * 1000),
            "用户ID": user_id,
            "平台": adapter_name,
            "客户标识": customer_key,
            "客户昵称": nickname,
            "客户头像": avatar,
            "客户性别": _gender_text(gender),
            "客户备注": remark,
            "客户标签": "、".join(tags) if tags else "",
            "用户问题": "【营销推广】",
            "AI回复": content,
            "意图标签": "其他",
            "会话总结": "营销推广消息",
            "情绪风险": "正常",
            "是否已处理": "已处理",
        }
        record_id = await self._write_record(fields, context="营销推广")
        if record_id:
            logger.info("营销推广已写入飞书: customer=%s", customer_key)
        return bool(record_id)

    async def list_records(self, page_size: int = 100, max_pages: int = 10) -> list[dict]:
        """读交互记录供管理页展示（按时间倒序，最新在前）。
        支持 page_token 分页，最多翻 max_pages 页。"""
        token = await self._get_token()
        c = self._get_http()
        rows = []
        page_token = None
        for _ in range(max_pages):
            url = (f"{_BASE}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}"
                   f"/records?page_size={page_size}")
            if page_token:
                url += f"&page_token={page_token}"
            r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
            d = r.json()
            if d.get("code") != 0:
                logger.error("飞书读取失败 code=%s msg=%s", d.get("code"), d.get("msg"))
                break
            items = d.get("data", {}).get("items", [])

            def _txt(v):
                if isinstance(v, list):
                    return "".join(x.get("text", "") for x in v if isinstance(x, dict))
                return str(v) if v is not None else ""

            for it in items:
                f = it.get("fields", {})
                ts = f.get("时间")
                user_id = _txt(f.get("用户ID"))
                adapter_name = _txt(f.get("平台")) or "official_kf"
                customer_key = _txt(f.get("客户标识")) or make_customer_key(
                    adapter_name, user_id
                )
                row = {
                    "record_id": it.get("record_id", ""),
                    "time": ts if isinstance(ts, (int, float)) else None,
                    "user_id": user_id,
                    "adapter_name": adapter_name,
                    "platform": adapter_name,
                    "platform_label": PLATFORM_LABELS.get(adapter_name, adapter_name),
                    "customer_key": customer_key,
                    "session_id": _txt(f.get("会话ID")),
                    "msg_id": _txt(f.get("消息ID")),
                    "assignee": _txt(f.get("处理人")),
                    "accepted_at": f.get("接单时间") if isinstance(f.get("接单时间"), (int, float)) else None,
                    "resolved_at": f.get("关闭时间") if isinstance(f.get("关闭时间"), (int, float)) else None,
                    "resolution_note": _txt(f.get("处理结果")),
                    "customer_name": _txt(f.get("客户昵称")),
                    "customer_avatar": _txt(f.get("客户头像")),
                    "customer_gender": _txt(f.get("客户性别")),
                    "customer_remark": _txt(f.get("客户备注")),
                    "customer_tags": _txt(f.get("客户标签")),
                    "question": _txt(f.get("用户问题")),
                    "reply": _txt(f.get("AI回复")),
                    "intent": f.get("意图标签"),
                    "summary": _txt(f.get("会话总结")),
                    "emotion": f.get("情绪风险"),
                    "status": f.get("是否已处理"),
                }
                # 画像字段
                for feishu_name, _ in _PROFILE_FIELDS:
                    row[feishu_name] = _txt(f.get(feishu_name))
                rows.append(row)
            # 是否还有下一页
            if not d.get("data", {}).get("has_more"):
                break
            page_token = d.get("data", {}).get("page_token")
            if not page_token:
                break

        # 按时间倒序（None 排最后）
        rows.sort(key=lambda x: x["time"] or 0, reverse=True)
        return rows

    async def list_customers(self, page_size: int = 500, max_pages: int = 5) -> list[dict]:
        """按客户分组返回交互记录，每个客户一个卡片，包含消息列表。
        结构: [{user_id, nickname, avatar, gender, remark, tags,
                last_time, message_count, unread, messages: [{time, question, reply, ...}]}]"""
        rows = await self.list_records(page_size=page_size, max_pages=max_pages)
        if not rows:
            return []
        # 按渠道命名空间客户标识分组，防止不同平台同名ID碰撞
        groups: dict[str, list] = {}
        for row in rows:
            customer_key = row.get("customer_key", "")
            if not customer_key:
                continue
            groups.setdefault(customer_key, []).append(row)
        customers = []
        for customer_key, msgs in groups.items():
            msgs.sort(key=lambda x: x.get("time") or 0)
            first = msgs[-1]
            adapter_name = first.get("adapter_name", "official_kf")
            customer = {
                "customer_key": customer_key,
                "user_id": first.get("user_id", ""),
                "adapter_name": adapter_name,
                "platform": adapter_name,
                "platform_label": PLATFORM_LABELS.get(
                    adapter_name, first.get("platform_label", adapter_name)
                ),
                "nickname": first.get("customer_name", ""),
                "avatar": first.get("customer_avatar", ""),
                "gender": first.get("customer_gender", ""),
                "remark": first.get("customer_remark", ""),
                "tags": first.get("customer_tags", ""),
                "last_time": first.get("time"),
                "message_count": len(msgs),
                "messages": msgs,
            }
            # 画像字段（取最新一条记录的画像）
            for feishu_name, _ in _PROFILE_FIELDS:
                customer[feishu_name] = first.get(feishu_name, "")
            customers.append(customer)
        # 按最后消息时间倒序（最近活跃的客户排在前面）
        customers.sort(key=lambda x: x["last_time"] or 0, reverse=True)
        return customers

    async def claim_pending_records(
        self, customer_key: str, assignee: str, msg_id: str = ""
    ) -> int:
        """为对应交接问答写入处理人与接单时间，但保持待处理状态。"""
        rows = await self.list_records(page_size=500, max_pages=5)
        now_ms = int(time.time() * 1000)
        updated = 0
        for row in rows:
            if row.get("customer_key") != customer_key or row.get("status") != "待处理":
                continue
            row_msg_id = row.get("msg_id", "")
            if msg_id and row_msg_id != msg_id:
                continue
            if await self._update_record(
                row.get("record_id", ""),
                {
                    "处理人": assignee or "后台同事",
                    "接单时间": row.get("accepted_at") or now_ms,
                },
                context="接单待处理记录",
            ):
                updated += 1
        return updated

    async def resolve_pending_records(
        self, customer_key: str, assignee: str, note: str = ""
    ) -> int:
        """关闭该渠道客户的历史待处理问答，并写入完整处理信息。"""
        rows = await self.list_records(page_size=500, max_pages=5)
        now_ms = int(time.time() * 1000)
        updated = 0
        for row in rows:
            if row.get("customer_key") != customer_key or row.get("status") != "待处理":
                continue
            if await self._update_record(
                row.get("record_id", ""),
                {
                    "是否已处理": "已处理",
                    "处理人": assignee or "后台同事",
                    "接单时间": row.get("accepted_at") or now_ms,
                    "关闭时间": now_ms,
                    "处理结果": note[:2000] or "后台同事已完成处理",
                },
                context="关闭待处理记录",
            ):
                updated += 1
        return updated

    async def get_customer_profile(self, customer_key: str) -> dict | None:
        """按渠道客户标识获取最新画像快照。"""
        cached = self.get_cached_customer_profile(customer_key)
        if cached:
            return cached
        rows = await self.list_records(page_size=500, max_pages=3)
        for row in rows:
            if row.get("customer_key") == customer_key:
                profile = {}
                for feishu_name, _ in _PROFILE_FIELDS:
                    value = row.get(feishu_name, "")
                    if value:
                        profile[feishu_name] = value
                if profile:
                    self._profile_cache[customer_key] = (time.time(), profile)
                    return profile
                return None
        return None

    async def check_health(self) -> bool:
        """健康检查：尝试获取 token，成功说明飞书凭据有效。"""
        try:
            await self._get_token()
            return True
        except Exception:
            return False