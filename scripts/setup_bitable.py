"""scripts/setup_bitable.py — 一键在飞书多维表格建好三张运行时表 + 字段。

运行时三表（存原始实时数据，指标脚本日后从这里统计）：
  conversations（会话）/ messages（消息明细）/ users（用户）
字段设计 = AGENT_SPEC 表头 + 价值指标统计所需字段（见 value_metrics.py / output_1）。

用法：.venv/bin/python scripts/setup_bitable.py
  - 复用 base 里已有的默认表作为 conversations（改名+建字段）
  - 新建 messages、users 两张表
  - 跑完打印三张表的 table_id，请回填到 .env

幂等性：字段已存在会被飞书拒绝(报错跳过)，可安全重跑；表不会重复建（按名字检查）。
飞书字段类型：文本=1 数字=2 单选=3 日期=5（本脚本日期统一用文本存 ISO 字符串，便于跨表JOIN与人读）。
"""
import os
import sys
import httpx
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

APP_ID = os.getenv("FEISHU_APP_ID")
SECRET = os.getenv("FEISHU_APP_SECRET")
APP_TOKEN = os.getenv("FEISHU_BITABLE_APP_TOKEN")
EXISTING_TABLE = os.getenv("FEISHU_TABLE_CONVERSATIONS")  # 默认表，复用为 conversations
BASE = "https://open.feishu.cn/open-apis"

TEXT, NUMBER, SINGLE_SELECT, DATETIME = 1, 2, 3, 5

# 三张表的字段设计：(字段名, 类型)
TABLES = {
    "conversations": [
        ("session_id", TEXT), ("user_id", TEXT), ("platform", TEXT),
        ("started_at", TEXT), ("ended_at", TEXT), ("intent", TEXT),
        ("status", TEXT), ("resolved_by", TEXT), ("satisfaction", TEXT),
    ],
    "messages": [
        ("msg_id", TEXT), ("session_id", TEXT), ("direction", TEXT),
        ("msg_type", TEXT), ("content", TEXT), ("created_at", TEXT),
        ("latency_ms", NUMBER), ("intent", TEXT), ("confidence", NUMBER),
        ("is_fallback", TEXT), ("need_human", TEXT),
    ],
    "users": [
        ("user_id", TEXT), ("platform_openid", TEXT), ("first_seen", TEXT),
        ("tags", TEXT),
    ],
}


def get_token(c):
    r = c.post(f"{BASE}/auth/v3/tenant_access_token/internal",
               json={"app_id": APP_ID, "app_secret": SECRET}).json()
    if r.get("code") != 0:
        sys.exit(f"拿 token 失败: {r}")
    return r["tenant_access_token"]


def list_tables(c, h):
    r = c.get(f"{BASE}/bitable/v1/apps/{APP_TOKEN}/tables", headers=h).json()
    return {t["name"]: t["table_id"] for t in r.get("data", {}).get("items", [])}


def rename_table(c, h, table_id, new_name):
    c.patch(f"{BASE}/bitable/v1/apps/{APP_TOKEN}/tables/{table_id}",
            headers=h, json={"name": new_name})


def create_table(c, h, name):
    r = c.post(f"{BASE}/bitable/v1/apps/{APP_TOKEN}/tables",
               headers=h, json={"table": {"name": name}}).json()
    if r.get("code") != 0:
        sys.exit(f"建表 {name} 失败: {r}")
    return r["data"]["table_id"]


def existing_fields(c, h, table_id):
    r = c.get(f"{BASE}/bitable/v1/apps/{APP_TOKEN}/tables/{table_id}/fields", headers=h).json()
    return {f["field_name"] for f in r.get("data", {}).get("items", [])}


def add_field(c, h, table_id, name, ftype):
    r = c.post(f"{BASE}/bitable/v1/apps/{APP_TOKEN}/tables/{table_id}/fields",
               headers=h, json={"field_name": name, "type": ftype}).json()
    return r.get("code") == 0, r.get("msg")


def main():
    with httpx.Client(timeout=20) as c:
        h = {"Authorization": f"Bearer {get_token(c)}"}
        existing = list_tables(c, h)
        result = {}

        for tname, fields in TABLES.items():
            if tname == "conversations":
                # 复用默认表
                table_id = EXISTING_TABLE
                rename_table(c, h, table_id, "conversations")
                print(f"[复用] 默认表 → conversations  ({table_id})")
            elif tname in existing:
                table_id = existing[tname]
                print(f"[已存在] {tname}  ({table_id})")
            else:
                table_id = create_table(c, h, tname)
                print(f"[新建] {tname}  ({table_id})")
            result[tname] = table_id

            have = existing_fields(c, h, table_id)
            for fname, ftype in fields:
                if fname in have:
                    continue
                ok, msg = add_field(c, h, table_id, fname, ftype)
                print(f"    {'✅' if ok else '⏭'} 字段 {fname}" + ("" if ok else f" ({msg})"))

        print("\n=== 回填到 .env ===")
        print(f"FEISHU_TABLE_CONVERSATIONS={result['conversations']}")
        print(f"FEISHU_TABLE_MESSAGES={result['messages']}")
        print(f"FEISHU_TABLE_USERS={result['users']}")


if __name__ == "__main__":
    main()
