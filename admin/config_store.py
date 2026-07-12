"""admin.config_store — 管理页配置的读写（单一数据源）。

配置存 admin_config.json（项目根），包含：
  - agent: 模型/温度/额外人设追加
  - handoff: 关联人工策略（电话/微信号/触发关键词/提示语）
  - admin_password: 管理页登录口令

知识库文件单独存 knowledge/ 目录（不在此文件里）。
所有字段都有默认值，文件缺失时用默认，保证首次运行不崩。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict

_CONFIG_PATH = Path(__file__).parent.parent / "admin_config.json"
_lock = threading.Lock()

_DEFAULTS: Dict[str, Any] = {
    "agent": {
        "model": "deepseek-v4-flash",
        "temperature": 0.7,
        "extra_persona": "",          # 追加到基础 system prompt 后的自定义人设
    },
    "handoff": {
        "enabled": True,
        "contact_type": "微信号",       # 电话 / 微信号
        "contact_value": "",           # 具体号码
        "trigger_keywords": ["投诉", "退货", "退款", "人工", "换货"],
        "reply_template": "这个问题需要人工客服为您处理，请联系 {contact_type}：{contact_value}",
    },
    "admin_password": "admin123",       # ⚠️ 首次登录后请在页面改掉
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


def load_config() -> Dict[str, Any]:
    """读配置，缺失字段用默认补齐。"""
    with _lock:
        return _deep_merge(_DEFAULTS, _read_raw())


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """整体保存（先与现有合并，避免漏字段）。"""
    with _lock:
        merged = _deep_merge(_deep_merge(_DEFAULTS, _read_raw()), cfg)
        _CONFIG_PATH.write_text(
            json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        return merged


def update_section(section: str, values: Dict[str, Any]) -> Dict[str, Any]:
    """更新某一节（agent / handoff）。"""
    with _lock:
        cfg = _deep_merge(_DEFAULTS, _read_raw())
        cfg[section] = _deep_merge(cfg.get(section, {}), values)
        _CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return cfg
