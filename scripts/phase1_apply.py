#!/usr/bin/env python3
"""Phase 1 代码变更脚本：models.py + impl.py + bitable_cs.py"""
import sys

# === 1. models.py ===
path = '/home/ubuntu/kf-service/core/models.py'
with open(path, 'r', encoding='utf-8') as f:
    content = f.read()

old = '    emotion_risk: Optional[str] = None  # 情绪风险 低/中/高（飞书表"情绪风险"列）'
new = '''    emotion_risk: Optional[str] = None  # 情绪风险 低/中/高（飞书表"情绪风险"列）
    # ── 客户画像标签（AI推断，每次对话顺带产出） ──
    purchase_intent: Optional[str] = None      # 购买意愿 高意向/中意向/低意向/无意向
    personality_type: Optional[str] = None      # 性格倾向 急躁型/理性型/犹豫型/社交型/谨慎型
    comm_preference: Optional[str] = None       # 沟通偏好 直接了当/详细解释/情感共鸣/数据驱动
    product_interest: Optional[str] = None      # 产品关注点 自由文本
    price_sensitivity: Optional[str] = None     # 价格敏感度 高/中/低
    decision_stage: Optional[str] = None        # 决策阶段 认知期/比较期/决策期/已成交/售后期
    service_preference: Optional[str] = None    # 服务偏好 自助优先/人工陪伴/专家咨询
    sentiment_trend: Optional[str] = None       # 情感倾向 积极/中性/消极/波动'''

if old not in content:
    print("ERROR: models.py marker not found")
    sys.exit(1)
content = content.replace(old, new)
with open(path, 'w', encoding='utf-8') as f:
    f.write(content)
print("[OK] models.py — ReplyMeta +8 fields")

# === 2. impl.py ===
path = '/home/ubuntu/kf-service/agent/impl.py'
with open(path, 'r', encoding='utf-8') as f:
    content = f.read()

# 2a. Extend JSON instruction string
old_json = '''             "emotion_risk(情绪风险，只能从[正常,不满,需预警]中选一个)"}'''
new_json = '''             "emotion_risk(情绪风险，只能从[正常,不满,需预警]中选一个)；"
             "purchase_intent(购买意愿，只能从[高意向,中意向,低意向,无意向]中选一个，判断依据：是否主动询价、是否询问购买流程、是否表达明确需求)；"
             "personality_type(性格倾向，只能从[急躁型,理性型,犹豫型,社交型,谨慎型]中选一个，判断依据：语速/语气/决策风格/提问方式)；"
             "comm_preference(沟通偏好，只能从[直接了当,详细解释,情感共鸣,数据驱动]中选一个)；"
             "product_interest(产品关注点，自由文本，提炼客户最关心的1-3个话题)；"
             "price_sensitivity(价格敏感度，只能从[高,中,低]中选一个)；"
             "decision_stage(决策阶段，只能从[认知期,比较期,决策期,已成交,售后期]中选一个)；"
             "service_preference(服务偏好，只能从[自助优先,人工陪伴,专家咨询]中选一个)；"
             "sentiment_trend(情感倾向，只能从[积极,中性,消极,波动]中选一个)"}'''

if old_json not in content:
    print("ERROR: impl.py JSON marker not found")
    sys.exit(1)
content = content.replace(old_json, new_json)

# 2b. Extend ReplyMeta construction
old_meta = '''                    meta=ReplyMeta(intent=data.get("intent"),
                                   confidence=data.get("confidence"),
                                   is_fallback=data.get("is_fallback", False),
                                   summary=data.get("summary"),
                                   emotion_risk=data.get("emotion_risk"))'''
new_meta = '''                    meta=ReplyMeta(intent=data.get("intent"),
                                   confidence=data.get("confidence"),
                                   is_fallback=data.get("is_fallback", False),
                                   summary=data.get("summary"),
                                   emotion_risk=data.get("emotion_risk"),
                                   purchase_intent=data.get("purchase_intent"),
                                   personality_type=data.get("personality_type"),
                                   comm_preference=data.get("comm_preference"),
                                   product_interest=data.get("product_interest"),
                                   price_sensitivity=data.get("price_sensitivity"),
                                   decision_stage=data.get("decision_stage"),
                                   service_preference=data.get("service_preference"),
                                   sentiment_trend=data.get("sentiment_trend"))'''

if old_meta not in content:
    print("ERROR: impl.py ReplyMeta marker not found")
    sys.exit(1)
content = content.replace(old_meta, new_meta)

# 2c. Enhance profile injection — add feishu profile reading + reply strategy hints
old_profile = '''        # 客户画像注入 system prompt
        profile_parts = []
        if msg.customer_name:
            profile_parts.append("昵称：" + msg.customer_name)
        if msg.customer_gender is not None:
            _g = {1: "男", 2: "女"}.get(msg.customer_gender, "未知")
            profile_parts.append("性别：" + _g)
        if msg.customer_remark:
            profile_parts.append("备注：" + msg.customer_remark)
        if msg.customer_tags:
            profile_parts.append("标签：" + "、".join(msg.customer_tags))
        if profile_parts:
            system_prompt += "\\n\\n== 客户画像 ==\\n" + "\\n".join(profile_parts)'''

new_profile = '''        # 客户画像注入 system prompt（A1基本属性 + A3 AI推断属性）
        profile_parts = []
        if msg.customer_name:
            profile_parts.append("昵称：" + msg.customer_name)
        if msg.customer_gender is not None:
            _g = {1: "男", 2: "女"}.get(msg.customer_gender, "未知")
            profile_parts.append("性别：" + _g)
        if msg.customer_remark:
            profile_parts.append("备注：" + msg.customer_remark)
        if msg.customer_tags:
            profile_parts.append("标签：" + "、".join(msg.customer_tags))
        # 从飞书读取历史画像标签并注入（A3 AI推断属性）
        if self._storage and hasattr(self._storage, "get_customer_profile"):
            try:
                cp = await self._storage.get_customer_profile(msg.user_id)
                if cp:
                    _pf_map = [
                        ("purchase_intent", "购买意愿"),
                        ("personality_type", "性格倾向"),
                        ("comm_preference", "沟通偏好"),
                        ("price_sensitivity", "价格敏感度"),
                        ("decision_stage", "决策阶段"),
                        ("product_interest", "关注话题"),
                        ("service_preference", "服务偏好"),
                        ("sentiment_trend", "情感倾向"),
                    ]
                    for _k, _label in _pf_map:
                        _v = cp.get(_k)
                        if _v:
                            profile_parts.append(f"{_label}：{_v}")
                    # 根据画像调整回复策略
                    _pt = cp.get("personality_type", "")
                    _cp = cp.get("comm_preference", "")
                    if "急躁" in _pt:
                        profile_parts.append("→ 回复策略：简短直接，快速给结论")
                    elif "犹豫" in _pt:
                        profile_parts.append("→ 回复策略：提供对比和推荐，降低决策成本")
                    elif "数据驱动" in _cp:
                        profile_parts.append("→ 回复策略：用数据和参数说话")
                    elif "情感共鸣" in _cp:
                        profile_parts.append("→ 回复策略：多用感性描述，拉近距离")
            except Exception as e:
                logger.warning("客户画像读取失败: user=%s err=%s", msg.user_id, e)
        if profile_parts:
            system_prompt += "\\n\\n== 客户画像 ==\\n" + "\\n".join(profile_parts)'''

if old_profile not in content:
    print("ERROR: impl.py profile injection marker not found")
    sys.exit(1)
content = content.replace(old_profile, new_profile)

with open(path, 'w', encoding='utf-8') as f:
    f.write(content)
print("[OK] impl.py — JSON prompt +8 tags, ReplyMeta +8 fields, profile injection enhanced")

# === 3. bitable_cs.py ===
path = '/home/ubuntu/kf-service/adapters/storage/bitable_cs.py'
with open(path, 'r', encoding='utf-8') as f:
    content = f.read()

# 3a. Update _OPTIONAL_CUSTOMER_FIELDS
old_opt = '_OPTIONAL_CUSTOMER_FIELDS = ["客户昵称", "客户头像", "客户性别", "客户备注", "客户标签"]'
new_opt = '''_OPTIONAL_CUSTOMER_FIELDS = [
    "客户昵称", "客户头像", "客户性别", "客户备注", "客户标签",
    "购买意愿", "性格倾向", "沟通偏好", "产品关注点", "价格敏感度",
    "决策阶段", "服务偏好", "情感倾向",
]'''
if old_opt not in content:
    print("ERROR: bitable_cs.py _OPTIONAL_CUSTOMER_FIELDS marker not found")
    sys.exit(1)
content = content.replace(old_opt, new_opt)

# 3b. Add profile fields to save_qa
old_sq = '''            "是否已处理": "待处理" if reply.need_human else "已处理",
        }
        return await self._write_record(fields, context="save_qa")'''
new_sq = '''            "是否已处理": "待处理" if reply.need_human else "已处理",
            # 客户画像标签（AI推断，每次对话顺带产出）
            "购买意愿": reply.meta.purchase_intent or "",
            "性格倾向": reply.meta.personality_type or "",
            "沟通偏好": reply.meta.comm_preference or "",
            "产品关注点": reply.meta.product_interest or "",
            "价格敏感度": reply.meta.price_sensitivity or "",
            "决策阶段": reply.meta.decision_stage or "",
            "服务偏好": reply.meta.service_preference or "",
            "情感倾向": reply.meta.sentiment_trend or "",
        }
        return await self._write_record(fields, context="save_qa")'''
if old_sq not in content:
    print("ERROR: bitable_cs.py save_qa marker not found")
    sys.exit(1)
content = content.replace(old_sq, new_sq)

# 3c. Add get_customer_profile method before check_health
old_h = '''    async def check_health(self) -> bool:'''
new_h = '''    async def get_customer_profile(self, user_id: str) -> dict:
        """从飞书表读取指定客户最近一次对话的画像标签（A3 AI推断属性）。
        返回 {purchase_intent, personality_type, ...} 或空 dict。"""
        token = await self._get_token()
        c = self._get_http()
        url = (f"{_BASE}/bitable/v1/apps/{self.app_token}/tables/{self.table_id}"
               f"/records/search?page_size=1")
        body = {
            "filter": {
                "conjunction": "and",
                "conditions": [
                    {"field_name": "用户ID", "operator": "is", "value": [user_id]}
                ]
            },
            "sort": [{"field_name": "时间", "desc": True}]
        }
        try:
            r = await c.post(url, headers={"Authorization": f"Bearer {token}"}, json=body)
            d = r.json()
            if d.get("code") != 0:
                return {}
            items = d.get("data", {}).get("items", [])
            if not items:
                return {}
            f = items[0].get("fields", {})

            def _txt(v):
                if isinstance(v, list):
                    return "".join(x.get("text", "") for x in v if isinstance(x, dict))
                return str(v) if v is not None else ""

            return {
                "purchase_intent": _txt(f.get("购买意愿")),
                "personality_type": _txt(f.get("性格倾向")),
                "comm_preference": _txt(f.get("沟通偏好")),
                "product_interest": _txt(f.get("产品关注点")),
                "price_sensitivity": _txt(f.get("价格敏感度")),
                "decision_stage": _txt(f.get("决策阶段")),
                "service_preference": _txt(f.get("服务偏好")),
                "sentiment_trend": _txt(f.get("情感倾向")),
            }
        except Exception as e:
            logger.warning("客户画像读取异常: user=%s err=%s", user_id, e)
            return {}

    async def check_health(self) -> bool:'''
if old_h not in content:
    print("ERROR: bitable_cs.py check_health marker not found")
    sys.exit(1)
content = content.replace(old_h, new_h)

with open(path, 'w', encoding='utf-8') as f:
    f.write(content)
print("[OK] bitable_cs.py — _OPTIONAL +8 fields, save_qa +8 fields, get_customer_profile added")
print("\n=== All 3 files updated successfully! ===")
