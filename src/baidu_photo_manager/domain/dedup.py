"""Zero-download MD5+size deduplication and deterministic primary copy selection."""
from __future__ import annotations

from .models import CloudFile, DirRuleAction, PhotoSourceTag

_TAG_PRIORITY = {
    PhotoSourceTag.CAMERA_PHOTO: 0,
    PhotoSourceTag.CAMERA_VIDEO: 0,
    PhotoSourceTag.LIVE_PHOTO_VIDEO: 1,
    PhotoSourceTag.OTHER: 2,
    PhotoSourceTag.WECHAT_MEDIA: 3,
    PhotoSourceTag.SCREENSHOT: 4,
    PhotoSourceTag.SMALL_JUNK: 5,
    PhotoSourceTag.ARCHIVE_SUSPECT: 6,
}


def dedup_key(file: CloudFile) -> str | None:
    """Only files with a non-empty, non-zero MD5 and positive size can participate in exact dedup."""
    if file.is_dir or file.size <= 0:
        return None
    md5 = (file.md5 or "").strip().lower()
    if not md5 or md5 == "0":
        return None
    return f"{md5}:{file.size}"


def resolve_dir_action(parent_dir: str, dir_rules: dict[str, DirRuleAction]) -> DirRuleAction:
    """Find most-specific directory rule matching parent_dir or its ancestors."""
    if not dir_rules:
        return DirRuleAction.UNSET
    cur = parent_dir or "/"
    while True:
        if cur in dir_rules:
            return dir_rules[cur]
        if cur == "/":
            break
        idx = cur.rfind("/")
        cur = cur[:idx] if idx > 0 else "/"
    return DirRuleAction.UNSET


def choose_primary_fs_id(
    files: list[CloudFile],
    dir_rules: dict[str, DirRuleAction] | None = None,
) -> int:
    """Deterministically select the best primary fs_id among duplicate candidates."""
    assert files, "choose_primary_fs_id requires at least one file"
    rules = dir_rules or {}

    def sort_key(f: CloudFile) -> tuple:
        action = resolve_dir_action(f.parent_dir, rules)
        action_rank = {
            DirRuleAction.INCLUDE: 0,
            DirRuleAction.UNSET: 1,
            DirRuleAction.EXCLUDE: 2,
        }[action]
        tag_rank = _TAG_PRIORITY.get(f.source_tag, 9)
        depth = 0 if f.parent_dir == "/" else f.parent_dir.count("/")
        mtime = f.local_mtime if f.local_mtime > 0 else (f.server_mtime if f.server_mtime > 0 else 2**31)
        return (action_rank, tag_rank, depth, mtime, f.fs_id)

    best = min(files, key=sort_key)
    return best.fs_id
