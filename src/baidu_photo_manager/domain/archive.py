"""Pure domain archive planner: layout paths, collision disambiguation, and directory ordering."""
from __future__ import annotations

import posixpath
import re

from .models import ArchiveItem, ArchiveLayout
from .parser import normalize_posix_path

_YM_RE = re.compile(r"^(\d{4})-(\d{2})$")


def validate_target_root(target_root: str) -> str:
    cleaned = (target_root or "").strip()
    if not cleaned:
        raise ValueError("Archive target root cannot be empty or /")
    norm = normalize_posix_path(cleaned)
    if norm == "/":
        raise ValueError("Archive target root cannot be /")
    return norm


def _compute_dest_dir(row: dict, norm_root: str, layout: ArchiveLayout) -> str:
    if layout == ArchiveLayout.PRESERVE_TREE:
        parent = normalize_posix_path(str(row.get("parent_dir") or "/"))
        if parent == "/":
            return norm_root
        return norm_root + parent

    ym = str(row.get("inferred_ym") or "").strip()
    m = _YM_RE.match(ym)
    if not m:
        return f"{norm_root}/未识别日期"
    year, _month = m.group(1), m.group(2)
    if layout == ArchiveLayout.BY_YEAR:
        return f"{norm_root}/{year}"
    return f"{norm_root}/{year}/{ym}"


def _required_ancestor_dirs(target_root: str, dest_dirs: set[str]) -> list[str]:
    all_dirs: set[str] = {target_root}
    for d in dest_dirs:
        cur = d
        while cur and cur != "/":
            all_dirs.add(cur)
            if cur == target_root:
                break
            cur = posixpath.dirname(cur) or "/"
    return sorted(all_dirs, key=lambda p: (p.count("/"), p))


def build_archive_plan(
    rows: list[dict],
    target_root: str,
    layout: ArchiveLayout = ArchiveLayout.BY_YEAR_MONTH,
    limit_items: int = 0,
    job_id: str = "",
) -> dict:
    """Build deterministic non-destructive copy plan with collision disambiguation."""
    norm_root = validate_target_root(target_root)
    root_prefix = norm_root + "/"

    filtered: list[dict] = []
    for r in rows:
        src_path = normalize_posix_path(str(r.get("path") or ""))
        if not src_path or src_path == "/":
            continue
        if src_path == norm_root or src_path.startswith(root_prefix):
            continue
        filtered.append(r)

    if limit_items > 0:
        filtered = filtered[: int(limit_items)]

    used_names: dict[str, set[str]] = {}
    dest_dirs: set[str] = set()
    items: list[ArchiveItem] = []
    total_bytes = 0
    renamed_collisions = 0

    for r in filtered:
        fs_id = int(r["fs_id"])
        src_path = normalize_posix_path(str(r["path"]))
        filename = str(r.get("filename") or posixpath.basename(src_path))
        size = int(r.get("size") or 0)
        dest_dir = _compute_dest_dir(r, norm_root, layout)
        dest_dirs.add(dest_dir)

        bucket = used_names.setdefault(dest_dir, set())
        candidate = filename
        if candidate.lower() in bucket:
            stem, ext = posixpath.splitext(filename)
            candidate = f"{stem}__{fs_id}{ext}"
            renamed_collisions += 1
        while candidate.lower() in bucket:
            stem, ext = posixpath.splitext(candidate)
            candidate = f"{stem}_dup{ext}"
        bucket.add(candidate.lower())

        items.append(
            ArchiveItem(
                job_id=job_id,
                fs_id=fs_id,
                src_path=src_path,
                dest_dir=dest_dir,
                target_name=candidate,
                size=size,
            )
        )
        total_bytes += size

    required_dirs = _required_ancestor_dirs(norm_root, dest_dirs) if items else [norm_root]
    return {
        "target_root": norm_root,
        "layout": layout.value,
        "required_dirs": required_dirs,
        "items": items,
        "total_items": len(items),
        "total_bytes": total_bytes,
        "renamed_collisions": renamed_collisions,
    }
