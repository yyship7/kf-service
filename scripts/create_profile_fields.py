#!/usr/bin/env python3
"""在飞书多维表格中创建8个客户画像字段"""
import os
from dotenv import load_dotenv
load_dotenv("/home/ubuntu/kf-service/.env")
import httpx

# 获取飞书token
r = httpx.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
    json={"app_id": os.getenv("FEISHU_APP_ID"), "app_secret": os.getenv("FEISHU_APP_SECRET")})
d = r.json()
token = d["tenant_access_token"]

app_token = os.getenv("FEISHU_BITABLE_APP_TOKEN")
table_id = os.getenv("FEISHU_TABLE_CONVERSATIONS")

fields_to_create = [
    {"field_name": "购买意愿", "type": 3, "property": {"options": [
        {"name": "高意向"}, {"name": "中意向"}, {"name": "低意向"}, {"name": "无意向"}
    ]}},
    {"field_name": "性格倾向", "type": 3, "property": {"options": [
        {"name": "急躁型"}, {"name": "理性型"}, {"name": "犹豫型"}, {"name": "社交型"}, {"name": "谨慎型"}
    ]}},
    {"field_name": "沟通偏好", "type": 3, "property": {"options": [
        {"name": "直接了当"}, {"name": "详细解释"}, {"name": "情感共鸣"}, {"name": "数据驱动"}
    ]}},
    {"field_name": "产品关注点", "type": 1},
    {"field_name": "价格敏感度", "type": 3, "property": {"options": [
        {"name": "高"}, {"name": "中"}, {"name": "低"}
    ]}},
    {"field_name": "决策阶段", "type": 3, "property": {"options": [
        {"name": "认知期"}, {"name": "比较期"}, {"name": "决策期"}, {"name": "已成交"}, {"name": "售后期"}
    ]}},
    {"field_name": "服务偏好", "type": 3, "property": {"options": [
        {"name": "自助优先"}, {"name": "人工陪伴"}, {"name": "专家咨询"}
    ]}},
    {"field_name": "情感倾向", "type": 3, "property": {"options": [
        {"name": "积极"}, {"name": "中性"}, {"name": "消极"}, {"name": "波动"}
    ]}},
]

c = httpx.Client(timeout=15)
headers = {"Authorization": f"Bearer {token}"}
url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields"

for field in fields_to_create:
    r = c.post(url, headers=headers, json=field)
    d = r.json()
    fname = field["field_name"]
    if d.get("code") == 0:
        print(f"[OK] {fname} 创建成功")
    else:
        print(f"[FAIL] {fname}: code={d.get('code')} msg={d.get('msg')}")
