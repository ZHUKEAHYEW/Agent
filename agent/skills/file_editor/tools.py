import json
import os
import re
from typing import List, Optional, Tuple
from path_utils import to_abs_path


COMMON_DIRECTORY_NAMES = {
    "desktop",
    "documents",
    "downloads",
    "movies",
    "music",
    "pictures",
    "public",
    "桌面",
    "文档",
    "下载",
    "下载内容",
}

SUPPORTED_SAVE_FORMATS = {"md", "docx", "txt"}
USER_DIRECTORY_ALIASES = {
    "desktop": "Desktop",
    "documents": "Documents",
    "downloads": "Downloads",
    "movies": "Movies",
    "music": "Music",
    "pictures": "Pictures",
    "public": "Public",
    "桌面": "Desktop",
    "文档": "Documents",
    "下载": "Downloads",
    "下载内容": "Downloads",
}

def _to_abs(path: str) -> str:
    return to_abs_path(path, alias_map=USER_DIRECTORY_ALIASES, anchor_file=__file__)


def _json_response(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _load_docx_document():
    try:
        from docx import Document  # type: ignore
        return Document, None
    except Exception as e:
        return None, f"缺少 python-docx 或导入失败: {e}"


def _read_text_file(path: str) -> Tuple[Optional[str], Optional[str]]:
    encodings = ["utf-8", "utf-8-sig", "gbk", "latin-1"]
    for enc in encodings:
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read(), None
        except Exception:
            continue
    return None, "无法按常见文本编码读取该文件。"


def _sanitize_filename(name: str) -> str:
    text = (name or "").strip()
    if not text:
        return "保存结果"
    text = re.sub(r'[\\/:*?"<>|]+', "_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text or "保存结果"


def _normalize_format(fmt: str) -> str:
    cleaned = (fmt or "md").lower().lstrip(".")
    return cleaned if cleaned in SUPPORTED_SAVE_FORMATS else "md"


def _ensure_extension(filename: str, fmt: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext in {".md", ".docx", ".txt"}:
        return filename
    return f"{filename}.{fmt}"


def _list_directory_preview(path: str, max_entries: int = 20) -> dict:
    if not path or not os.path.exists(path):
        return {
            "path": path,
            "exists": False,
            "count": 0,
            "items": [],
        }
    if not os.path.isdir(path):
        return {
            "path": path,
            "exists": True,
            "is_dir": False,
            "count": 0,
            "items": [],
        }

    items: List[dict] = []
    for name in sorted(os.listdir(path))[: max(1, min(max_entries, 50))]:
        full = os.path.join(path, name)
        items.append({
            "name": name,
            "path": full,
            "type": "dir" if os.path.isdir(full) else "file",
        })
    return {
        "path": path,
        "exists": True,
        "is_dir": True,
        "count": len(items),
        "items": items,
    }


def list_local_files(path: str, max_entries: int = 50, include_hidden: bool = False) -> str:
    target = _to_abs(path)
    if not os.path.exists(target):
        return _json_response({"status": "error", "message": "路径不存在。", "path": target})
    if not os.path.isdir(target):
        return _json_response({"status": "error", "message": "目标不是文件夹。", "path": target})

    max_entries = max(1, min(max_entries, 200))
    items = []
    try:
        names = sorted(os.listdir(target))
    except Exception as e:
        return _json_response({"status": "error", "message": f"列出目录失败: {e}", "path": target})

    for name in names:
        if not include_hidden and name.startswith("."):
            continue
        full = os.path.join(target, name)
        items.append({
            "name": name,
            "path": full,
            "type": "dir" if os.path.isdir(full) else "file",
        })
        if len(items) >= max_entries:
            break

    return _json_response({
        "status": "ok",
        "path": target,
        "count": len(items),
        "items": items,
        "truncated": len(items) >= max_entries and len(names) > len(items),
    })


def _looks_like_directory_path(raw_path: str, resolved_path: str) -> bool:
    text = (raw_path or "").strip()
    if not text:
        return False
    if os.path.isdir(resolved_path):
        return True
    if text.endswith("/") or text.endswith("\\"):
        return True
    base_name = os.path.basename(resolved_path.rstrip(os.sep)).lower()
    if base_name in COMMON_DIRECTORY_NAMES:
        return True
    return False


def _resolve_save_target(
    path: str,
    filename: str = "",
    title: str = "",
    file_format: str = "md",
) -> Tuple[str, str, bool, str]:
    raw_path = (path or "").strip()
    resolved_path = _to_abs(raw_path)
    fmt = _normalize_format(file_format)
    base_name = _sanitize_filename(filename or title or "保存结果")

    if _looks_like_directory_path(raw_path, resolved_path):
        final_name = _ensure_extension(base_name, fmt)
        return os.path.join(resolved_path, final_name), resolved_path, True, fmt

    ext = os.path.splitext(resolved_path)[1].lower()
    if ext in {".md", ".docx", ".txt"}:
        return resolved_path, os.path.dirname(resolved_path), False, ext.lstrip(".")

    if filename:
        final_name = _ensure_extension(_sanitize_filename(filename), fmt)
        return os.path.join(resolved_path, final_name), resolved_path, True, fmt

    if ext:
        return resolved_path, os.path.dirname(resolved_path), False, fmt

    final_name = _ensure_extension(_sanitize_filename(os.path.basename(resolved_path) or base_name), fmt)
    return os.path.join(os.path.dirname(resolved_path), final_name), os.path.dirname(resolved_path), False, fmt


def save_local_file(
    path: str,
    content: str,
    filename: str = "",
    title: str = "",
    file_format: str = "md",
    mode: str = "overwrite",
    create_dirs: bool = True,
) -> str:
    target, parent_dir, resolved_from_directory, final_format = _resolve_save_target(
        path=path,
        filename=filename,
        title=title,
        file_format=file_format,
    )
    mode = (mode or "overwrite").lower()

    if mode not in {"overwrite", "append"}:
        return _json_response({"status": "error", "message": "mode 仅支持 overwrite 或 append。", "path": target})

    if os.path.exists(target) and os.path.isdir(target):
        return _json_response({"status": "error", "message": "目标路径是目录，缺少文件名。", "path": target})

    parent_snapshot = _list_directory_preview(parent_dir)
    parent_created = False
    if parent_dir and not os.path.exists(parent_dir):
        if not create_dirs:
            return _json_response({
                "status": "error",
                "message": "目标目录不存在，且 create_dirs=false。",
                "path": target,
                "parent_directory": parent_snapshot,
            })
        os.makedirs(parent_dir, exist_ok=True)
        parent_created = True
        parent_snapshot = _list_directory_preview(parent_dir)
    elif parent_dir and not os.path.isdir(parent_dir):
        return _json_response({
            "status": "error",
            "message": "目标目录不是有效文件夹。",
            "path": target,
            "parent_directory": parent_snapshot,
        })

    if final_format == "docx":
        Document, error = _load_docx_document()
        if not Document:
            return _json_response({"status": "error", "message": error, "path": target})
        try:
            if mode == "append" and os.path.exists(target):
                doc = Document(target)
            else:
                doc = Document()
            for line in (content or "").splitlines() or [""]:
                doc.add_paragraph(line)
            doc.save(target)
        except Exception as e:
            return _json_response({
                "status": "error",
                "message": f"写入 docx 失败: {e}",
                "path": target,
                "parent_directory": parent_snapshot,
            })
    else:
        file_mode = "a" if mode == "append" else "w"
        try:
            with open(target, file_mode, encoding="utf-8") as f:
                f.write(content or "")
        except Exception as e:
            return _json_response({
                "status": "error",
                "message": f"写入失败: {e}",
                "path": target,
                "parent_directory": parent_snapshot,
            })

    return _json_response({
        "status": "ok",
        "path": target,
        "file_type": final_format,
        "mode": mode,
        "chars_written": len(content or ""),
        "resolved_from_directory": resolved_from_directory,
        "parent_created": parent_created,
        "parent_directory": parent_snapshot,
    })


def replace_text_in_file(path: str, old_text: str, new_text: str, replace_all: bool = True) -> str:
    target = _to_abs(path)
    if not os.path.exists(target) or not os.path.isfile(target):
        return _json_response({"status": "error", "message": "目标文件不存在。", "path": target})
    if not old_text:
        return _json_response({"status": "error", "message": "old_text 不能为空。", "path": target})

    ext = os.path.splitext(target)[1].lower()

    if ext == ".docx":
        Document, error = _load_docx_document()
        if not Document:
            return _json_response({"status": "error", "message": error, "path": target})
        try:
            doc = Document(target)
            replacements = 0
            for p in doc.paragraphs:
                count_here = p.text.count(old_text)
                if count_here <= 0:
                    continue
                if replace_all:
                    p.text = p.text.replace(old_text, new_text)
                    replacements += count_here
                else:
                    p.text = p.text.replace(old_text, new_text, 1)
                    replacements += 1
                    break
            doc.save(target)
            return _json_response({
                "status": "ok",
                "path": target,
                "file_type": "docx",
                "replacements": replacements,
            })
        except Exception as e:
            return _json_response({"status": "error", "message": f"修改 docx 失败: {e}", "path": target})

    text, error = _read_text_file(target)
    if error:
        return _json_response({"status": "error", "message": error, "path": target})

    raw = text or ""
    if replace_all:
        replacements = raw.count(old_text)
        updated = raw.replace(old_text, new_text)
    else:
        replacements = 1 if old_text in raw else 0
        updated = raw.replace(old_text, new_text, 1)

    try:
        with open(target, "w", encoding="utf-8") as f:
            f.write(updated)
        return _json_response({
            "status": "ok",
            "path": target,
            "file_type": ext or "text",
            "replacements": replacements,
        })
    except Exception as e:
        return _json_response({"status": "error", "message": f"写回失败: {e}", "path": target})


SKILL_MANIFEST = {
    "tools": [
        {
            "name": "list_local_files",
            "func": list_local_files,
            "spec": {
                "type": "function",
                "function": {
                    "name": "list_local_files",
                    "description": "列出本地文件夹中的文件和子文件夹。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "目标文件夹路径，例如 Desktop 或 /Users/.../Desktop。"},
                            "max_entries": {"type": "integer", "description": "最多返回多少项，默认 50。"},
                            "include_hidden": {"type": "boolean", "description": "是否包含隐藏文件，默认 false。"},
                        },
                        "required": ["path"],
                    },
                },
            },
        },
        {
            "name": "save_local_file",
            "func": save_local_file,
            "spec": {
                "type": "function",
                "function": {
                    "name": "save_local_file",
                    "description": "保存文本到本地 md/docx/txt 文件；会先在内部检查目标目录，再完成保存。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "目标路径；可以是完整文件路径，也可以是目录路径如 Desktop。"},
                            "content": {"type": "string", "description": "要保存的文本内容。"},
                            "filename": {"type": "string", "description": "可选文件名；当 path 是目录时优先使用。"},
                            "title": {"type": "string", "description": "可选标题；未提供 filename 时可用于生成文件名。"},
                            "file_format": {"type": "string", "description": "md/docx/txt，默认 md。"},
                            "mode": {"type": "string", "description": "overwrite 或 append，默认 overwrite。"},
                            "create_dirs": {"type": "boolean", "description": "是否自动创建目录，默认 true。"},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
        },
        {
            "name": "replace_text_in_file",
            "func": replace_text_in_file,
            "spec": {
                "type": "function",
                "function": {
                    "name": "replace_text_in_file",
                    "description": "在本地 md/docx 文件中替换文本。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "目标文件路径。"},
                            "old_text": {"type": "string", "description": "待替换旧文本。"},
                            "new_text": {"type": "string", "description": "替换后的新文本。"},
                            "replace_all": {"type": "boolean", "description": "是否替换全部，默认 true。"},
                        },
                        "required": ["path", "old_text", "new_text"],
                    },
                },
            },
        },
    ]
}
