import os
import re
from typing import Mapping


DEFAULT_PATH_KEYS = {"path", "output_path", "file_path", "dir", "directory", "folder"}


def project_user_home(anchor_file: str | None = None) -> str:
    """
    基于工程文件路径推导 /Users/<username>，避免依赖模型传入用户名。
    """
    base = os.path.abspath(anchor_file or __file__).replace("\\", "/")
    m = re.match(r"^(/Users/[^/]+)(?:/|$)", base)
    if m:
        return m.group(1)
    return os.path.expanduser("~")


def normalize_user_abs_path(value: str, anchor_file: str | None = None) -> str:
    """
    规范绝对路径中的 /Users/<other_user>/... 到当前工程用户目录。
    """
    text = str(value or "").strip()
    if not text:
        return text
    expanded = os.path.expanduser(text)
    normalized = expanded.replace("\\", "/")
    m = re.match(r"^/Users/[^/]+(?:/(.*))?$", normalized)
    if not m:
        return expanded
    tail = m.group(1) or ""
    home = project_user_home(anchor_file=anchor_file)
    if tail:
        return os.path.abspath(os.path.join(home, tail))
    return os.path.abspath(home)


def to_abs_path(path: str, alias_map: Mapping[str, str] | None = None, anchor_file: str | None = None) -> str:
    """
    将输入路径转为绝对路径，并对 /Users/<username> 进行当前用户归一化。
    支持目录别名（如 Desktop/桌面）。
    """
    raw = os.path.expanduser((path or "").strip())
    if not raw:
        return os.path.abspath(raw)

    if os.path.isabs(raw):
        return os.path.abspath(normalize_user_abs_path(raw, anchor_file=anchor_file))

    normalized = raw.replace("\\", "/")
    first_part = normalized.split("/", 1)[0].strip()
    if alias_map:
        alias_target = alias_map.get(first_part.lower()) or alias_map.get(first_part)
        if alias_target:
            remainder = normalized[len(first_part):].lstrip("/")
            home_target = os.path.join(project_user_home(anchor_file=anchor_file), alias_target)
            if remainder:
                return os.path.abspath(os.path.join(home_target, remainder))
            return os.path.abspath(home_target)

    return os.path.abspath(raw)


def normalize_tool_args(
    args: dict,
    path_keys: set[str] | None = None,
    anchor_file: str | None = None,
) -> tuple[dict, dict]:
    """
    在工具执行前统一修正路径参数。
    返回 (normalized_args, changed_map)。
    """
    if not isinstance(args, dict):
        return {}, {}
    path_keys = path_keys or DEFAULT_PATH_KEYS
    normalized = dict(args)
    changed = {}
    for key, value in args.items():
        if key not in path_keys or not isinstance(value, str):
            continue
        nv = normalize_user_abs_path(value, anchor_file=anchor_file)
        if nv != value:
            normalized[key] = nv
            changed[key] = {"from": value, "to": nv}
    return normalized, changed
