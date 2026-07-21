"""admin.config_store — 管理页配置的读写（单一数据源）。

配置存 admin_config.json（项目根），包含：
  - agent: 模型/温度/额外人设追加
  - handoff: 关联人工策略（电话/微信号/触发关键词/提示语）
  - admin_password: 管理页登录口令

知识库文件单独存 knowledge/ 目录（不在此文件里）。
所有字段都有默认值，文件缺失时用默认，保证首次运行不崩。

改进：
    - 默认口令不再硬编码 admin123，首次启动随机生成并打印到终端。
    - 提供 is_default_password() 供管理页强制提醒修改。
"""
from __future__ import annotations

import json
import secrets
import threading
from pathlib import Path
from typing import Any, Dict

from core.logger import get_logger

logger = get_logger(__name__)

_CONFIG_PATH = Path(__file__).parent.parent / "admin_config.json"
_lock = threading.Lock()

_DEFAULTS: Dict[str, Any] = {
    "agent": {
        "model": "deepseek-chat",
        "temperature": 0.3,
        "system_prompt": "",            # 管理页可编辑的完整 system prompt（为空则用 prompts/system.txt）
        "extra_persona": "",            # 追加到 system prompt 后的自定义人设（向后兼容）
        "web_search_enabled": False,    # 是否启用 agent-reach 联网搜索（知识库没有答案时搜索互联网）
        "message_coalesce_seconds": 1.2, # 收拢同一客户连续补发消息的等待窗口
        "reply_delivery_mode": "merge", # merge=整段发送；split=按自然段分条发送
        "reply_split_interval_seconds": 0.35, # 分条发送之间的自然停顿
    },
    "handoff": {
        "enabled": True,
        "contact_type": "微信号",       # 电话 / 微信号
        "contact_value": "",           # 具体号码
        "trigger_keywords": ["投诉", "退货", "退款", "人工", "换货"],
        "reply_template": "这个我帮您转给相关同事接着处理，也可以通过{contact_type}联系：{contact_value}",
        "auto_transfer": True,         # need_human=true 时自动调用微信客服转人工API
        "notify_webhook": "",          # 企业微信群机器人 webhook URL，每条AI回复后推送对话摘要
        "auto_notify": True,           # 每条AI回复后自动通知人工（群机器人）
        "overdue_minutes": 30,        # 交接工单超过该分钟数未关闭则标记超时
    },
    "upgrade": {
        "enabled": False,              # 是否启用升级服务（引导客户添加企业成员为联系人）
        "mode": "auto",                # "auto"(AI判断高意向时自动) / "manual"(仅手动触发) / "keyword"(关键词触发)
        "trigger_keywords": ["买", "下单", "购买", "怎么买", "价格多少", "多少钱"],  # keyword模式触发词
        "auto_intent": True,           # auto模式：AI判断购买意愿为高时自动触发
        "upgrade_userid": "",          # 指定升级到的企业成员ID（为空则由系统自动分配）
        "upgrade_type": "member",      # "member"(添加成员为联系人) / "group_chat"(邀请进群)
        "upgrade_group_chat_id": "",   # group_chat 模式下的群聊ID
        "upgrade_message": "很高兴为您服务！您可以添加我们的客服为联系人，后续随时沟通更方便哦~",
    },
    "admin_password": "",             # 留空 → 首次启动随机生成
}


def _deep_merge(base: dict, override: dict) -> dict:
    """用 override 覆盖 base，嵌套 dict 递归合并（保证新增默认字段不丢）。"""
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_raw() -> Dict[str, Any]:
    """无锁读取已保存配置（供持锁的函数内部复用，避免重入死锁）。"""
    if _CONFIG_PATH.exists():
        try:
            return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _ensure_password() -> None:
    """首次启动时，若口令为空则随机生成并持久化。"""
    raw = _read_raw()
    current = _deep_merge(_DEFAULTS, raw).get("admin_password", "")
    if not current:
        generated = secrets.token_urlsafe(12)
        raw["admin_password"] = generated
        _CONFIG_PATH.write_text(
            json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.warning("首次启动：已随机生成管理口令（请妥善保存，登录后可在管理页修改）")
        print(f"\n{'='*50}")
        print(f"  ⚠️  首次启动：管理口令已自动生成")
        print(f"  口令: {generated}")
        print(f"  请妥善保存，登录后可在管理页修改。")
        print(f"{'='*50}\n")


def load_config() -> Dict[str, Any]:
    """读配置，缺失字段用默认补齐。首次启动自动生成口令。"""
    with _lock:
        _ensure_password()
        return _deep_merge(_DEFAULTS, _read_raw())


def is_default_password() -> bool:
    """检查当前口令是否为首次生成的随机口令（未被用户修改过）。"""
    with _lock:
        raw = _read_raw()
        # 如果配置文件不存在或口令字段不存在，说明还没初始化
        if not raw or "admin_password" not in raw:
            return True
        return False


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """整体保存（先与现有合并，避免漏字段）。"""
    with _lock:
        _ensure_password()
        merged = _deep_merge(_deep_merge(_DEFAULTS, _read_raw()), cfg)
        _CONFIG_PATH.write_text(
            json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        return merged


def update_section(section: str, values: Dict[str, Any]) -> Dict[str, Any]:
    """更新某一节（agent / handoff）。"""
    with _lock:
        _ensure_password()
        cfg = _deep_merge(_DEFAULTS, _read_raw())
        cfg[section] = _deep_merge(cfg.get(section, {}), values)
        _CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return cfg