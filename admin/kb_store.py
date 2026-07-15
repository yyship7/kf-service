"""admin.kb_store — 知识库文件管理（操作 knowledge/ 目录）。

知识库策略：
  1) 文本类(.md/.txt)全量拼入 system prompt（向后兼容）。
  2) 上传类(.pdf/.docx/.csv/.json 等)存到 knowledge/ 目录，
     agent-reach 搜索时可读取这些文件做局部 RAG。
  3) 管理页支持直接上传文件（multipart/form-data）。

安全：文件名做净化，只允许白名单后缀，防目录穿越。
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Dict, List

_KB_DIR = Path(__file__).parent.parent / "knowledge"
# 文本类：可全量拼入 prompt
_TEXT_EXT = {".md", ".txt"}
# 上传类：存文件，agent 按需读取
_UPLOAD_EXT = {".md", ".txt", ".pdf", ".docx", ".doc", ".csv", ".json", ".xlsx", ".html", ".htm"}
_ALLOWED_EXT = _TEXT_EXT | _UPLOAD_EXT


def _safe_name(name: str) -> str:
    """净化文件名：去路径、去危险字符，保留中文/字母/数字/常见符号。"""
    name = Path(name).name  # 去掉任何路径部分
    name = re.sub(r"[^\w\u4e00-\u9fff.\- ]", "_", name)
    return name.strip() or "未命名.md"


def list_files() -> List[Dict]:
    """列出知识库文件：名称、大小、类型、内容预览。"""
    _KB_DIR.mkdir(exist_ok=True)
    out = []
    for f in sorted(_KB_DIR.glob("*")):
        if f.suffix.lower() in _ALLOWED_EXT and f.is_file():
            text = ""
            preview = ""
            if f.suffix.lower() in _TEXT_EXT:
                text = f.read_text(encoding="utf-8", errors="ignore")
                preview = text[:120]
            out.append({
                "name": f.name,
                "size": f.stat().st_size,
                "type": "text" if f.suffix.lower() in _TEXT_EXT else "upload",
                "preview": preview,
            })
    return out


def read_file(name: str) -> str:
    f = _KB_DIR / _safe_name(name)
    if not f.exists() or f.suffix.lower() not in _ALLOWED_EXT:
        raise FileNotFoundError(name)
    if f.suffix.lower() in _TEXT_EXT:
        return f.read_text(encoding="utf-8", errors="ignore")
    # 非文本文件返回提示
    return f"[二进制文件 {f.name}，大小 {f.stat().st_size} 字节，请下载查看]"


def save_file(name: str, content: str) -> Dict:
    """新建或覆盖一个文本类知识库文件。"""
    _KB_DIR.mkdir(exist_ok=True)
    safe = _safe_name(name)
    if Path(safe).suffix.lower() not in _ALLOWED_EXT:
        safe += ".md"
    f = _KB_DIR / safe
    f.write_text(content, encoding="utf-8")
    return {"name": safe, "size": f.stat().st_size}


def save_upload(filename: str, file_data: bytes) -> Dict:
    """保存上传的二进制文件（PDF/Word/Excel 等）到 knowledge/ 目录。"""
    _KB_DIR.mkdir(exist_ok=True)
    safe = _safe_name(filename)
    suffix = Path(safe).suffix.lower()
    if suffix not in _ALLOWED_EXT:
        safe += ".md"  # 不认识的扩展名默认加 .md
        suffix = ".md"
    f = _KB_DIR / safe
    f.write_bytes(file_data)
    return {
        "name": safe,
        "size": f.stat().st_size,
        "type": "text" if suffix in _TEXT_EXT else "upload",
    }


def delete_file(name: str) -> bool:
    f = _KB_DIR / _safe_name(name)
    if f.exists() and f.suffix.lower() in _ALLOWED_EXT:
        f.unlink()
        return True
    return False
