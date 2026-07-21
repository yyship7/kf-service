"""知识库文件管理：上传时抽取文本，确保所有“已生效”文件都可被检索。"""
from __future__ import annotations

import csv
import io
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, Iterator, List

_KB_DIR = Path(__file__).parent.parent / "knowledge"
_TEXT_EXT = {".md", ".txt"}
_UPLOAD_EXT = {".pdf", ".docx", ".csv", ".json", ".xlsx", ".html", ".htm"}
_ALLOWED_EXT = _TEXT_EXT | _UPLOAD_EXT
_EXTRACTED_DIR_NAME = ".extracted"
_MAX_EXTRACTED_CHARS = 2_000_000


class KnowledgeExtractionError(ValueError):
    """文件格式支持，但内容无法抽取为可检索文本。"""


def _safe_name(name: str) -> str:
    """净化文件名：去路径、去危险字符，保留中文/字母/数字/常见符号。"""
    name = Path(name).name
    name = re.sub(r"[^\w\u4e00-\u9fff.\- ]", "_", name)
    return name.strip() or "未命名.md"


def _extracted_dir() -> Path:
    path = _KB_DIR / _EXTRACTED_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _extracted_path(name: str) -> Path:
    return _extracted_dir() / f"{_safe_name(name)}.txt"


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise KnowledgeExtractionError("文件编码无法识别，请另存为 UTF-8 后重试")


def _clean_extracted_text(text: str) -> str:
    text = text.replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text).strip()
    if not text:
        raise KnowledgeExtractionError("未抽取到文字内容；扫描版文件请先完成 OCR")
    if len(text) > _MAX_EXTRACTED_CHARS:
        text = text[:_MAX_EXTRACTED_CHARS]
    return text


def _extract_pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise KnowledgeExtractionError("缺少 PDF 解析组件 pypdf") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = []
        for index, page in enumerate(reader.pages, start=1):
            content = (page.extract_text() or "").strip()
            if content:
                pages.append(f"## 第 {index} 页\n{content}")
        return "\n\n".join(pages)
    except KnowledgeExtractionError:
        raise
    except Exception as exc:
        raise KnowledgeExtractionError(f"PDF 解析失败：{exc}") from exc


def _extract_docx(data: bytes) -> str:
    try:
        from docx import Document
    except ImportError as exc:
        raise KnowledgeExtractionError("缺少 Word 解析组件 python-docx") from exc
    try:
        document = Document(io.BytesIO(data))
        blocks = [paragraph.text.strip() for paragraph in document.paragraphs if paragraph.text.strip()]
        for table_index, table in enumerate(document.tables, start=1):
            rows = []
            for row in table.rows:
                values = [cell.text.replace("\n", " ").strip() for cell in row.cells]
                if any(values):
                    rows.append(" | ".join(values))
            if rows:
                blocks.append(f"## 表格 {table_index}\n" + "\n".join(rows))
        return "\n\n".join(blocks)
    except Exception as exc:
        raise KnowledgeExtractionError(f"Word 解析失败：{exc}") from exc


def _extract_xlsx(data: bytes) -> str:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise KnowledgeExtractionError("缺少 Excel 解析组件 openpyxl") from exc
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheets = []
        for worksheet in workbook.worksheets:
            rows = []
            for row in worksheet.iter_rows(values_only=True):
                values = [str(value).strip() if value is not None else "" for value in row]
                while values and not values[-1]:
                    values.pop()
                if any(values):
                    rows.append(" | ".join(values))
            if rows:
                sheets.append(f"## 工作表：{worksheet.title}\n" + "\n".join(rows))
        workbook.close()
        return "\n\n".join(sheets)
    except Exception as exc:
        raise KnowledgeExtractionError(f"Excel 解析失败：{exc}") from exc


class _ReadableHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._ignored_depth += 1
        elif tag.lower() in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._ignored_depth:
            self._ignored_depth -= 1
        elif tag.lower() in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data)


def _extract_content(name: str, data: bytes) -> str:
    suffix = Path(name).suffix.lower()
    if suffix in _TEXT_EXT:
        text = _decode_text(data)
    elif suffix == ".pdf":
        text = _extract_pdf(data)
    elif suffix == ".docx":
        text = _extract_docx(data)
    elif suffix == ".xlsx":
        text = _extract_xlsx(data)
    elif suffix == ".csv":
        decoded = _decode_text(data)
        rows = csv.reader(io.StringIO(decoded))
        text = "\n".join(" | ".join(cell.strip() for cell in row) for row in rows)
    elif suffix == ".json":
        try:
            parsed = json.loads(_decode_text(data))
            text = json.dumps(parsed, ensure_ascii=False, indent=2)
        except Exception as exc:
            raise KnowledgeExtractionError(f"JSON 解析失败：{exc}") from exc
    elif suffix in {".html", ".htm"}:
        parser = _ReadableHTMLParser()
        try:
            parser.feed(_decode_text(data))
            text = "".join(parser.parts)
        except Exception as exc:
            raise KnowledgeExtractionError(f"HTML 解析失败：{exc}") from exc
    else:
        raise KnowledgeExtractionError(
            "不支持该格式；请上传 MD、TXT、PDF、DOCX、CSV、JSON、XLSX 或 HTML"
        )
    return _clean_extracted_text(text)


def _ensure_extracted(source: Path) -> tuple[str, str]:
    """返回抽取文本和状态；历史文件在首次访问时自动补建索引。"""
    if source.suffix.lower() in _TEXT_EXT:
        text = _extract_content(source.name, source.read_bytes())
        return text, "ready"
    extracted = _extracted_path(source.name)
    if extracted.exists() and extracted.stat().st_mtime >= source.stat().st_mtime:
        return extracted.read_text(encoding="utf-8", errors="ignore"), "ready"
    text = _extract_content(source.name, source.read_bytes())
    extracted.write_text(text, encoding="utf-8")
    return text, "ready"


def list_files() -> List[Dict]:
    """列出知识文件及真实索引状态。"""
    _KB_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for source in sorted(_KB_DIR.glob("*")):
        if not source.is_file() or source.suffix.lower() not in _ALLOWED_EXT:
            continue
        try:
            text, status = _ensure_extracted(source)
            error = ""
        except KnowledgeExtractionError as exc:
            text, status, error = "", "error", str(exc)
        out.append(
            {
                "name": source.name,
                "size": source.stat().st_size,
                "type": "text" if source.suffix.lower() in _TEXT_EXT else "upload",
                "editable": source.suffix.lower() in _TEXT_EXT,
                "indexed": status == "ready",
                "extraction_status": status,
                "extracted_chars": len(text),
                "extraction_error": error,
                "preview": text[:160],
            }
        )
    return out


def read_file(name: str) -> str:
    source = _KB_DIR / _safe_name(name)
    if not source.exists() or source.suffix.lower() not in _ALLOWED_EXT:
        raise FileNotFoundError(name)
    text, _ = _ensure_extracted(source)
    return text


def save_file(name: str, content: str) -> Dict:
    """新建或覆盖文本知识；二进制扩展名会自动改为 .md。"""
    _KB_DIR.mkdir(parents=True, exist_ok=True)
    safe = _safe_name(name)
    if Path(safe).suffix.lower() not in _TEXT_EXT:
        safe += ".md"
    source = _KB_DIR / safe
    source.write_text(content, encoding="utf-8")
    text = _clean_extracted_text(content)
    return {
        "name": safe,
        "size": source.stat().st_size,
        "type": "text",
        "indexed": True,
        "extracted_chars": len(text),
    }


def save_upload(filename: str, file_data: bytes) -> Dict:
    """先解析、后保存；解析失败的文件不会伪装成已生效知识。"""
    _KB_DIR.mkdir(parents=True, exist_ok=True)
    safe = _safe_name(filename)
    suffix = Path(safe).suffix.lower()
    if suffix not in _ALLOWED_EXT:
        raise KnowledgeExtractionError(
            "不支持该格式；请上传 MD、TXT、PDF、DOCX、CSV、JSON、XLSX 或 HTML"
        )
    text = _extract_content(safe, file_data)
    source = _KB_DIR / safe
    source.write_bytes(file_data)
    if suffix not in _TEXT_EXT:
        _extracted_path(safe).write_text(text, encoding="utf-8")
    return {
        "name": safe,
        "size": source.stat().st_size,
        "type": "text" if suffix in _TEXT_EXT else "upload",
        "indexed": True,
        "extraction_status": "ready",
        "extracted_chars": len(text),
    }


def iter_search_documents() -> Iterator[tuple[str, str]]:
    """遍历所有已成功抽取的检索文档；失败文件被跳过。"""
    _KB_DIR.mkdir(parents=True, exist_ok=True)
    for source in sorted(_KB_DIR.glob("*")):
        if not source.is_file() or source.suffix.lower() not in _ALLOWED_EXT:
            continue
        try:
            text, _ = _ensure_extracted(source)
        except KnowledgeExtractionError:
            continue
        yield source.stem, text


def delete_file(name: str) -> bool:
    source = _KB_DIR / _safe_name(name)
    if not source.exists() or source.suffix.lower() not in _ALLOWED_EXT:
        return False
    source.unlink()
    extracted = _extracted_path(source.name)
    if extracted.exists():
        extracted.unlink()
    return True
