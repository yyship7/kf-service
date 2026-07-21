"""app_factory — 统一装配工厂（消除 main 与 webhook_kf 的重复装配逻辑）。

两个入口（main.py / webhook_kf.py）共用此工厂，换平台/换存储只改这里。

支持多适配器并行：
  - official_kf: 企业微信客服主通道（历史内部标识，保留兼容）
  - wecom_kf: 可选的企业微信客服附加通道
  - wx_shop_kf: 微信小店原生客服 API
"""
from __future__ import annotations

import os
from functools import lru_cache

from agent.impl import SelfHostedAgent
from adapters.platform.official_kf import OfficialKfAdapter
from adapters.storage.bitable_cs import BitableCSStorage


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _wecom_kf_config_complete() -> bool:
    """附加企业微信客服仅在 API 与回调配置全部完整时启用。"""
    return bool(
        (_env("WECOM_KF_CORP_ID") or _env("WEIXIN_CORP_ID"))
        and _env("WECOM_KF_SECRET")
        and _env("WECOM_KF_OPEN_KFID")
        and _env("WECOM_KF_CALLBACK_TOKEN")
        and len(_env("WECOM_KF_CALLBACK_AESKEY")) == 43
    )


def _wx_shop_config_complete() -> bool:
    """微信小店仅在 API 与回调配置全部完整时启用。"""
    return bool(
        _env("WX_SHOP_APPID")
        and _env("WX_SHOP_APPSECRET")
        and _env("WX_SHOP_CALLBACK_TOKEN")
        and len(_env("WX_SHOP_CALLBACK_AESKEY")) == 43
    )


@lru_cache(maxsize=1)
def build_app_context() -> dict:
    """统一装配 adapter / agent / storage，返回上下文字典。
    
    默认装配 official_kf（企业微信客服主通道，保留历史内部标识）。
    WECOM_KF 全套配置完整时，额外装配企业微信客服附加通道。
    WX_SHOP 全套配置完整时，额外装配微信小店客服。
    
    返回 dict 包含:
      - adapter: 主适配器（official_kf），向后兼容
      - agent: AI 核心引擎
      - storage: 存储层
      - adapters: 多适配器字典 {"official_kf": ..., "wecom_kf": ..., "wx_shop_kf": ...}
    """
    adapter = OfficialKfAdapter()
    agent = SelfHostedAgent()
    storage = BitableCSStorage()

    # 多适配器注册表
    adapters = {"official_kf": adapter}

    # 可选的企业微信客服附加通道
    if _wecom_kf_config_complete():
        from adapters.platform.wecom_kf import WeComKfAdapter
        adapters["wecom_kf"] = WeComKfAdapter()
        # 如果主适配器未配置，用 wecom_kf 作为主适配器
        if not os.getenv("WEIXIN_KF_SECRET", ""):
            adapter = adapters["wecom_kf"]

    # 微信小店客服 API（独立通道）
    if _wx_shop_config_complete():
        from adapters.platform.wx_shop_kf import WxShopKfAdapter
        adapters["wx_shop_kf"] = WxShopKfAdapter()

    return {"adapter": adapter, "agent": agent, "storage": storage, "adapters": adapters}


def reset_app_context() -> None:
    """测试或显式重载配置时清理进程内应用上下文。"""
    build_app_context.cache_clear()