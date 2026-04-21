import json
import os
import re
from typing import Optional, Tuple
from path_utils import to_abs_path


def _json_response(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _to_abs(path: str) -> str:
    return to_abs_path(path, anchor_file=__file__)


def _read_text_file(path: str) -> Tuple[Optional[str], Optional[str]]:
    encodings = ["utf-8", "utf-8-sig", "gbk", "latin-1"]
    for enc in encodings:
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read(), None
        except Exception:
            continue
    return None, "无法按常见文本编码读取该文件。"


def _read_docx_text(path: str) -> Tuple[Optional[str], Optional[str]]:
    try:
        from docx import Document  # type: ignore
    except Exception as e:
        return None, f"缺少 python-docx 或导入失败: {e}"
    try:
        doc = Document(path)
        return "\n".join(p.text for p in doc.paragraphs), None
    except Exception as e:
        return None, f"读取 docx 失败: {e}"


def _read_pdf_text(path: str) -> Tuple[Optional[str], Optional[str]]:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except Exception as e:
            return None, f"缺少 pypdf/PyPDF2 或导入失败: {e}"
    try:
        reader = PdfReader(path)
        parts = []
        for page in reader.pages:
            parts.append(page.extract_text() or "")
        return "\n".join(parts), None
    except Exception as e:
        return None, f"读取 pdf 失败: {e}"


def _extract_text(path: str) -> Tuple[Optional[str], Optional[str], str]:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        text, err = _read_docx_text(path)
        return text, err, "docx"
    if ext == ".pdf":
        text, err = _read_pdf_text(path)
        return text, err, "pdf"
    text, err = _read_text_file(path)
    return text, err, ext or "text"


def _simple_summary(text: str, max_points: int = 8, max_chars: int = 1600) -> dict:
    raw = str(text or "")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    headings = [ln for ln in lines if re.match(r"^(#{1,6}\s+|第[一二三四五六七八九十0-9]+[章节部分]|[0-9]+\.)", ln)]
    sentences = re.split(r"[。！？!?;\n]+", raw)
    key_points = []
    seen = set()
    for seg in headings + sentences:
        s = seg.strip()
        if len(s) < 8:
            continue
        if s in seen:
            continue
        seen.add(s)
        key_points.append(s[:120])
        if len(key_points) >= max_points:
            break
    summary_text = "；".join(key_points)
    if len(summary_text) > max_chars:
        summary_text = summary_text[:max_chars] + "..."
    return {
        "summary": summary_text or (raw[:max_chars] + ("..." if len(raw) > max_chars else "")),
        "key_points": key_points[:max_points],
    }


def summarize_local_document(path: str, max_chars: int = 500000, max_points: int = 8) -> str:
    target = _to_abs(path)
    if not os.path.exists(target):
        return _json_response({"status": "error", "message": "文件不存在。", "path": target})
    if not os.path.isfile(target):
        return _json_response({"status": "error", "message": "目标不是文件。", "path": target})

    try:
        max_chars = int(max_chars)
    except Exception:
        max_chars = 500000
    max_chars = max(1000, min(max_chars, 2000000))
    max_points = max(3, min(int(max_points), 20))

    text, err, file_type = _extract_text(target)
    if err:
        return _json_response({"status": "error", "message": err, "path": target, "file_type": file_type})

    raw = str(text or "")
    clipped = raw[:max_chars]
    parsed = _simple_summary(clipped, max_points=max_points)
    return _json_response({
        "status": "ok",
        "path": target,
        "file_type": file_type,
        "total_chars": len(raw),
        "analyzed_chars": len(clipped),
        "truncated_for_analysis": len(raw) > len(clipped),
        "summary": parsed["summary"],
        "key_points": parsed["key_points"],
    })


def read_local_file_full(path: str, max_chars: int = 2000000) -> str:
    target = _to_abs(path)
    if not os.path.exists(target):
        return _json_response({"status": "error", "message": "文件不存在。", "path": target})
    if not os.path.isfile(target):
        return _json_response({"status": "error", "message": "目标不是文件。", "path": target})

    try:
        max_chars = int(max_chars)
    except Exception:
        max_chars = 2000000
    if max_chars <= 0:
        max_chars = 20000000
    max_chars = max(500, min(max_chars, 20000000))

    text, err, file_type = _extract_text(target)
    if err:
        return _json_response({"status": "error", "message": err, "path": target, "file_type": file_type})

    raw = str(text or "")
    content = raw[:max_chars]
    truncated = len(raw) > len(content)
    payload = {
        "status": "ok",
        "path": target,
        "file_type": file_type,
        "total_chars": len(raw),
        "returned_chars": len(content),
        "truncated": truncated,
        "content": content,
    }
    if truncated:
        payload["message"] = f"内容较长，当前已返回 {len(content)} 字符；请增大 max_chars 继续读取。"
    return _json_response(payload)


SKILL_MANIFEST = {
    "tools": [
        {
            "name": "summarize_local_document",
            "func": summarize_local_document,
            "spec": {
                "type": "function",
                "function": {
                    "name": "summarize_local_document",
                    "description": "读取本地文档（pdf/docx/md/txt）并生成摘要与要点。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "目标文件路径。"},
                            "max_chars": {"type": "integer", "description": "用于分析的最大字符数，默认 500000。"},
                            "max_points": {"type": "integer", "description": "输出要点数量，默认 8。"},
                        },
                        "required": ["path"],
                    },
                },
            },
        },
        {
            "name": "read_local_file_full",
            "func": read_local_file_full,
            "spec": {
                "type": "function",
                "function": {
                    "name": "read_local_file_full",
                    "description": "读取本地文件完整原文（pdf/docx/md/txt）；适用于需要全文而非摘要的场景。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "目标文件路径。"},
                            "max_chars": {"type": "integer", "description": "最大返回字符数，默认 2000000，最大 20000000；传入 <=0 时按上限读取。"},
                        },
                        "required": ["path"],
                    },
                },
            },
        },
    ]
}
