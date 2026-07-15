"""core.logger — 结构化日志配置，全项目统一使用。

替代散落各处的 print()，输出到 stdout，格式包含时间/级别/模块/消息。
配合 systemd journal 或 docker logs 自动收集。
"""
from __future__ import annotations

import logging
import sys


def setup_logging(level: str = "INFO") -> None:
    """配置根 logger，全项目只需调一次（webhook/main 入口处）。"""
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(handler)
    # 降低第三方库噪音
    logging.getLogger("httpx").setLevel("WARNING")
    logging.getLogger("openai").setLevel("WARNING")


def get_logger(name: str) -> logging.Logger:
    """各模块用 get_logger(__name__) 获取 logger。"""
    return logging.getLogger(name)
