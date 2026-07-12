"""admin.kb_store — 知识库文件管理（操作 knowledge/ 目录）。

知识库策略(demo)：knowledge/ 下所有 .md/.txt 文件内容全量拼进 system prompt。
所以"上传知识库" = 把文件写进 knowledge/；"删除" = 删文件。agent 每次回复动态读取，即时生效。

安全：文件名做净化，只允许 .md/.txt，防目录穿越。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List

_KB_DIR = Path(__file__).parent.parent / "knowledge"
_ALLOWED_EXT = {".md", ".txt"}


def _safe_name(name: str) -> str:
    """净化文件名：去路径、去危险字符，保留中文/字母/数字/常见符号。"""
    name = Path(name).name  # 去掉任何路径部分
    name = re.sub(r"[^\w\u4e00-\u9fff.\- ]", "_", name)
    return name.strip() or "未命名.md"


def list_files() -> List[Dict]:
    """列出知识库文件：名称、大小、内容预览。"""
    _KB_DIR.mkdir(exist_ok=True)
    out = []
    for f in sorted(_KB_DIR.glob("*")):
        if f.suffix.lower() in _ALLOWED_EXT and f.is_file():
            text = f.read_text(encoding="utf-8", errors="ignore")
            out.append({
                "name": f.name,
                "size": f.stat().st_size,
                "preview": text[:120],
            })
    return out


def read_file(name: str) -> str:
    f = _KB_DIR / _safe_name(name)
    if not f.exists() or f.suffix.lower() not in _ALLOWED_EXT:
        raise FileNotFoundError(name)
    return f.read_text(encoding="utf-8", errors="ignore")


def save_file(name: str, content: str) -> Dict:
    """新建或覆盖一个知识库文件。"""
    _KB_DIR.mkdir(exist_ok=True)
    safe = _safe_name(name)
    if Path(safe).suffix.lower() not in _ALLOWED_EXT:
        safe += ".md"
    f = _KB_DIR / safe
    f.write_text(content, encoding="utf-8")
    return {"name": safe, "size": f.stat().st_size}


def delete_file(name: str) -> bool:
    f = _KB_DIR / _safe_name(name)
    if f.exists() and f.suffix.lower() in _ALLOWED_EXT:
        f.unlink()
        return True
    return False
