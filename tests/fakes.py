"""In-memory test doubles: ManualClock and FakeBaiduClient with fault injection."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace

from baidu_photo_manager.domain.models import (
    AuthExpiredError,
    BaiduApiError,
    CloudFile,
    CopyItemResult,
    FileMetaResult,
    QuotaInfo,
    RateLimitedError,
)
from baidu_photo_manager.domain.parser import normalize_posix_path, split_parent_dir

# Valid 1x1 PNG binary
TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


class ManualClock:
    """Deterministic virtual clock; sleep() advances time immediately without wall-clock delay."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._now = start
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._now += seconds
            self.sleeps.append(seconds)


@dataclass
class FaultRule:
    """Programmable fault triggered on matching call."""

    kind: str  # "rate_limit" | "auth_expired" | "api_error" | "crash"
    remaining: int = 1  # -1 means persistent
    errno: int = 31034
    message: str = "injected fault"


def make_cloud_file(
    fs_id: int,
    path: str,
    *,
    size: int = 2_000_000,
    md5: str = "",
    category: int = 3,
    is_dir: bool = False,
    local_mtime: int = 1_714_559_412,
    server_mtime: int = 1_714_560_000,
    scan_source: str = "fake",
    thumb_url: str = "",
) -> CloudFile:
    norm = normalize_posix_path(path)
    parent, name = split_parent_dir(norm)
    ext = "" if is_dir else (f".{name.rsplit('.', 1)[1].lower()}" if "." in name else "")
    if not thumb_url and not is_dir:
        thumb_url = f"https://thumbnail0.baidupcs.com/thumbnail/fake_{fs_id}"
    return CloudFile(
        fs_id=fs_id,
        path=norm,
        parent_dir=parent,
        filename=name,
        ext=ext,
        size=0 if is_dir else size,
        md5="" if is_dir else md5,
        category=category,
        is_dir=is_dir,
        local_mtime=local_mtime,
        server_mtime=server_mtime,
        scan_source=scan_source,
        thumb_url=thumb_url,
    )


class FakeBaiduClient:
    """Deterministic in-memory Baidu Netdisk fake with page slicing and fault injection."""

    def __init__(
        self,
        *,
        files: list[CloudFile] | None = None,
        quota: QuotaInfo | None = None,
        category_only_ids: set[int] | None = None,
    ) -> None:
        self.files: list[CloudFile] = list(files or [])
        self.quota = quota or QuotaInfo(
            total_bytes=5 * 1024**4,
            used_bytes=1 * 1024**4,
            free_bytes=4 * 1024**4,
            is_vip=True,
        )
        # If set, categorylist only returns items whose fs_id is in category_only_ids (simulates missed HEIC/RAW/MOV)
        self.category_only_ids = category_only_ids
        self.category_calls: list[tuple[int, int, int]] = []
        self.list_dir_calls: list[tuple[str, int, int]] = []
        self.filemeta_calls: list[list[int]] = []
        self.thumb_fetches: list[str] = []
        self.created_dirs: list[str] = []
        self.copied_records: list[dict] = []
        self.copy_call_count = 0
        self.existing_dest_paths: set[str] = set()
        self.partial_fail_paths: set[str] = set()
        self._faults: dict[tuple[str, str], list[FaultRule]] = {}
        self.auth_valid = True

    def inject_fault(self, op: str, key: str, rule: FaultRule) -> None:
        """Register fault for (op, key): e.g. ('category:3', 'start=200') or ('tree', '/bad')."""
        self._faults.setdefault((op, key), []).append(rule)

    def _maybe_trigger(self, op: str, key: str) -> None:
        if not self.auth_valid:
            raise AuthExpiredError(-6, "Fake cookie expired")
        rules = self._faults.get((op, key), [])
        for rule in rules:
            if rule.remaining == 0:
                continue
            if rule.remaining > 0:
                rule.remaining -= 1
            if rule.kind == "rate_limit":
                raise RateLimitedError(rule.errno, rule.message)
            if rule.kind == "auth_expired":
                self.auth_valid = False
                raise AuthExpiredError(-6, rule.message)
            if rule.kind == "crash":
                raise RuntimeError(rule.message)
            raise BaiduApiError(rule.errno, rule.message)

    def get_quota(self) -> QuotaInfo:
        if not self.auth_valid:
            raise AuthExpiredError(-6, "Fake cookie expired")
        return self.quota

    def list_category(
        self,
        category: int,
        start: int = 0,
        num: int = 1000,
    ) -> tuple[list[CloudFile], bool]:
        self.category_calls.append((category, start, num))
        self._maybe_trigger(f"category:{category}", f"start={start}")

        matched = [
            f for f in self.files
            if not f.is_dir
            and f.category == category
            and (self.category_only_ids is None or f.fs_id in self.category_only_ids)
        ]
        matched.sort(key=lambda x: x.fs_id)
        page = matched[start : start + num]
        has_more = (start + num) < len(matched)
        return [replace(f) for f in page], has_more

    def list_dir(
        self,
        dir_path: str,
        start: int = 0,
        num: int = 1000,
    ) -> tuple[list[CloudFile], bool]:
        norm = normalize_posix_path(dir_path)
        self.list_dir_calls.append((norm, start, num))
        self._maybe_trigger("tree", norm)

        children = [f for f in self.files if f.parent_dir == norm and f.path != "/"]
        children.sort(key=lambda x: (0 if x.is_dir else 1, x.fs_id))
        page = children[start : start + num]
        has_more = (start + num) < len(children)
        return [replace(f) for f in page], has_more

    def get_file_metas(self, fs_ids: list[int]) -> dict[int, FileMetaResult]:
        if not self.auth_valid:
            raise AuthExpiredError(-6, "Fake cookie expired")
        self.filemeta_calls.append(list(fs_ids))
        by_id = {f.fs_id: f for f in self.files}
        out: dict[int, FileMetaResult] = {}
        for fid in fs_ids:
            f = by_id.get(fid)
            if f:
                out[fid] = FileMetaResult(
                    fs_id=fid,
                    thumb_url=f.thumb_url or f"https://thumbnail0.baidupcs.com/thumbnail/fresh_{fid}",
                    md5=f.md5,
                    size=f.size,
                )
        return out

    def fetch_thumbnail_bytes(self, url: str) -> bytes:
        self.thumb_fetches.append(url)
        return TINY_PNG_BYTES

    def create_dir(self, dir_path: str) -> bool:
        norm = normalize_posix_path(dir_path)
        self._maybe_trigger("archive_dir", norm)
        if norm not in self.created_dirs:
            self.created_dirs.append(norm)
        return True

    def copy_files(self, specs: list[dict]) -> list[CopyItemResult]:
        self.copy_call_count += 1
        self._maybe_trigger("archive_copy", f"call={self.copy_call_count}")
        if specs:
            self._maybe_trigger("archive_copy", f"src={normalize_posix_path(specs[0]['src_path'])}")
        results: list[CopyItemResult] = []
        for s in specs:
            src = normalize_posix_path(s["src_path"])
            dest_path = f"{normalize_posix_path(s['dest_dir'])}/{s['target_name']}"
            if src in self.partial_fail_paths:
                results.append(CopyItemResult(src_path=src, status="failed", errno=111, message="injected item fail"))
            elif dest_path in self.existing_dest_paths:
                results.append(CopyItemResult(src_path=src, status="skipped_existing", errno=-8, message="already exists"))
            else:
                self.existing_dest_paths.add(dest_path)
                self.copied_records.append({"src_path": src, "dest_path": dest_path})
                results.append(CopyItemResult(src_path=src, status="done", errno=0))
        return results
