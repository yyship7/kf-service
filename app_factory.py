"""app_factory — 统一装配工厂（消除 main 与 webhook_kf 的重复装配逻辑）。

两个入口（main.py / webhook_kf.py）共用此工厂，换平台/换存储只改这里。

支持多适配器并行：
  - official_kf: 公众号客服（已有）
  - wecom_kf: 企业微信客服多场景（小店/视频号/小程序/外部网页）
  - wx_shop_kf: 微信小店原生客服 API
"""
from __future__ import annotations

import os
from functools import lru_cache

from agent.impl import SelfHostedAgent
from adapters.platform.official_kf import OfficialKfAdapter
from adapters.storage.bitable_cs import BitableCSStorage


@lru_cache(maxsize=1)
def build_app_context() -> dict:
    """统一装配 adapter / agent / storage，返回上下文字典。
    
    默认装配 official_kf（公众号客服）。
    如果配置了 WECOM_KF_SECRET，则额外装配 wecom_kf（企业微信客服多场景）。
    如果配置了 WX_SHOP_APPID + WX_SHOP_APPSECRET，则额外装配 wx_shop_kf（微信小店客服）。
    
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

    # 企业微信客服（多场景：小店/视频号/小程序/外部网页）
    wecom_secret = os.getenv("WECOM_KF_SECRET", "")
    if wecom_secret:
        from adapters.platform.wecom_kf import WeComKfAdapter
        adapters["wecom_kf"] = WeComKfAdapter()
        # 如果主适配器未配置，用 wecom_kf 作为主适配器
        if not os.getenv("WEIXIN_KF_SECRET", ""):
            adapter = adapters["wecom_kf"]

    # 微信小店客服 API（独立通道）
    shop_appid = os.getenv("WX_SHOP_APPID", "")
    shop_secret = os.getenv("WX_SHOP_APPSECRET", "")
    if shop_appid and shop_secret:
        from adapters.platform.wx_shop_kf import WxShopKfAdapter
        adapters["wx_shop_kf"] = WxShopKfAdapter()

    return {"adapter": adapter, "agent": agent, "storage": storage, "adapters": adapters}


def reset_app_context() -> None:
    """测试或显式重载配置时清理进程内应用上下文。"""
    build_app_context.cache_clear()