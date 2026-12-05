"""Pure Baidu Netdisk response parsers, path helpers, and secret redaction."""
from __future__ import annotations

import posixpath
import re
from typing import Iterable

from .models import (
    AuthExpiredError,
    BaiduApiError,
    CloudFile,
    FileMetaResult,
    QuotaInfo,
    RateLimitedError,
)

_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_RATE_LIMIT_ERRNOS = {31034, 31326, -32, 429, 9019}


def normalize_posix_path(path: str) -> str:
    if not path:
        return "/"
    cleaned = posixpath.normpath(path.replace("\\", "/"))
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned


def split_parent_dir(path: str) -> tuple[str, str]:
    norm = normalize_posix_path(path)
    if norm == "/":
        return "/", ""
    parent = posixpath.dirname(norm) or "/"
    name = posixpath.basename(norm)
    return parent, name


def is_standard_md5(value: str) -> bool:
    return bool(value and _MD5_RE.match(value.strip()))


def mask_secret(value: str, prefix: int = 4, suffix: int = 4) -> str:
    if not value:
        return ""
    if len(value) <= prefix + suffix:
        return "*" * len(value)
    return f"{value[:prefix]}***{value[-suffix:]}"


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    result = text
    for sec in secrets:
        if sec:
            result = result.replace(sec, "***REDACTED***")
    return result


def check_baidu_errno(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise BaiduApiError(-1, "Malformed Baidu API payload: expected dict")
    errno = payload.get("errno")
    if errno is None:
        raise BaiduApiError(-1, "Malformed Baidu API payload: missing errno")
    errno_int = int(errno)
    if errno_int == 0:
        return
    msg = str(payload.get("errmsg") or payload.get("show_msg") or f"errno={errno_int}")
    if errno_int == -6:
        raise AuthExpiredError(errno_int, f"Cookie expired or unauthorized (errno=-6): {msg}")
    if errno_int in _RATE_LIMIT_ERRNOS:
        raise RateLimitedError(errno_int, f"Baidu rate limited (errno={errno_int}): {msg}")
    raise BaiduApiError(errno_int, msg)


def parse_quota(payload: dict) -> QuotaInfo:
    check_baidu_errno(payload)
    total = int(payload.get("total", 0) or 0)
    used = int(payload.get("used", 0) or 0)
    free = max(0, total - used)
    is_vip = bool(
        payload.get("sbox_total", 0)
        or payload.get("is_vip")
        or payload.get("vip_type", 0)
        or total > 2 * (1024**4)
    )
    return QuotaInfo(total_bytes=total, used_bytes=used, free_bytes=free, is_vip=is_vip)


def _extract_thumb_url(item: dict) -> str:
    thumbs = item.get("thumbs")
    if isinstance(thumbs, dict):
        for key in ("url3", "url2", "url1", "icon"):
            val = thumbs.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
    return ""


def _parse_file_item(item: dict, scan_source: str) -> CloudFile | None:
    if not isinstance(item, dict):
        return None
    fs_id = item.get("fs_id")
    raw_path = item.get("path")
    if fs_id is None or not raw_path:
        return None
    norm_path = normalize_posix_path(str(raw_path))
    parent_dir, fallback_name = split_parent_dir(norm_path)
    filename = str(item.get("server_filename") or fallback_name)
    is_dir = bool(int(item.get("isdir", 0) or 0))
    ext = "" if is_dir else posixpath.splitext(filename)[1].lower()
    size = 0 if is_dir else int(item.get("size", 0) or 0)
    raw_md5 = str(item.get("md5") or "").strip()
    if raw_md5 == "0":
        raw_md5 = ""
    return CloudFile(
        fs_id=int(fs_id),
        path=norm_path,
        parent_dir=parent_dir,
        filename=filename,
        ext=ext,
        size=size,
        md5=raw_md5,
        category=int(item.get("category", 6) or 6),
        is_dir=is_dir,
        local_mtime=int(item.get("local_mtime", 0) or 0),
        server_mtime=int(item.get("server_mtime", 0) or 0),
        scan_source=scan_source,
        thumb_url=_extract_thumb_url(item),
    )


def _resolve_has_more(payload: dict, returned_count: int, requested_num: int | None) -> bool:
    if payload.get("has_more") is not None:
        return bool(payload["has_more"])
    return bool(requested_num and requested_num > 0 and returned_count >= requested_num)


def parse_category_list_response(
    payload: dict,
    scan_source: str = "category",
    requested_num: int | None = None,
) -> tuple[list[CloudFile], bool]:
    check_baidu_errno(payload)
    items_raw = payload.get("info")
    if not isinstance(items_raw, list):
        items_raw = payload.get("list") or []
    files: list[CloudFile] = []
    for item in items_raw:
        parsed = _parse_file_item(item, scan_source)
        if parsed is not None:
            files.append(parsed)
    has_more = _resolve_has_more(payload, len(files), requested_num)
    return files, has_more


def parse_dir_list_response(
    payload: dict,
    scan_source: str = "tree",
    requested_num: int | None = None,
) -> tuple[list[CloudFile], bool]:
    check_baidu_errno(payload)
    items_raw = payload.get("list")
    if not isinstance(items_raw, list):
        items_raw = []
    files: list[CloudFile] = []
    for item in items_raw:
        parsed = _parse_file_item(item, scan_source)
        if parsed is not None:
            files.append(parsed)
    has_more = _resolve_has_more(payload, len(files), requested_num)
    return files, has_more


def parse_filemetas_response(payload: dict) -> dict[int, FileMetaResult]:
    check_baidu_errno(payload)
    items_raw = payload.get("info")
    if not isinstance(items_raw, list):
        items_raw = []
    result: dict[int, FileMetaResult] = {}
    for item in items_raw:
        if not isinstance(item, dict) or item.get("fs_id") is None:
            continue
        fs_id = int(item["fs_id"])
        result[fs_id] = FileMetaResult(
            fs_id=fs_id,
            thumb_url=_extract_thumb_url(item),
            md5=str(item.get("md5") or "").strip(),
            size=int(item.get("size", 0) or 0),
        )
    return result
