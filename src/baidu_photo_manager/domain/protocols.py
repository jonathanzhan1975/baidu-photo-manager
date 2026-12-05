"""Abstract protocols decoupling application workflows from concrete adapters."""
from __future__ import annotations

from typing import Protocol

from .models import (
    ArchiveItem,
    ArchiveJob,
    ArchiveJobStatus,
    ArchiveLayout,
    CloudFile,
    CopyItemResult,
    DecisionStatus,
    DirRuleAction,
    FileMetaResult,
    QuotaInfo,
    ScanCheckpoint,
    ScanJob,
    ScanJobStatus,
    ScanMode,
)


class ClockProtocol(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class BaiduClientProtocol(Protocol):
    def get_quota(self) -> QuotaInfo: ...

    def list_category(
        self,
        category: int,
        start: int = 0,
        num: int = 1000,
    ) -> tuple[list[CloudFile], bool]:
        """Return (items, has_more)."""
        ...

    def list_dir(
        self,
        dir_path: str,
        start: int = 0,
        num: int = 1000,
    ) -> tuple[list[CloudFile], bool]:
        """Return (items, has_more) for one directory page."""
        ...

    def get_file_metas(self, fs_ids: list[int]) -> dict[int, FileMetaResult]: ...

    def fetch_thumbnail_bytes(self, url: str) -> bytes: ...

    def create_dir(self, dir_path: str) -> bool: ...

    def copy_files(self, specs: list[dict]) -> list[CopyItemResult]: ...


class CredentialStoreProtocol(Protocol):
    def save(self, bduss: str, stoken: str) -> None: ...
    def load(self) -> tuple[str, str] | None: ...
    def get_masked_status(self) -> dict: ...


class ThumbnailCacheProtocol(Protocol):
    def get(self, fs_id: int) -> bytes | None: ...
    def put(self, fs_id: int, data: bytes) -> None: ...


class RepositoryProtocol(Protocol):
    def upsert_files_batch(self, files: list[CloudFile]) -> int: ...
    def get_file_by_fs_id(self, fs_id: int) -> CloudFile | None: ...
    def update_thumb_url(self, fs_id: int, thumb_url: str) -> None: ...
    def apply_live_photo_pairs(self, pairs: dict[int, int]) -> int: ...
    def list_mov_and_photo_candidates(self) -> list[CloudFile]: ...

    def create_scan_job(
        self,
        job_id: str,
        mode: ScanMode,
        root_path: str,
        include_videos: bool,
        now_ts: float,
        defer_my_resources: bool = True,
    ) -> ScanJob: ...

    def get_scan_job(self, job_id: str) -> ScanJob | None: ...
    def get_latest_scan_job(self) -> ScanJob | None: ...
    def update_scan_job(
        self,
        job_id: str,
        *,
        status: ScanJobStatus | None = None,
        last_error: str | None = None,
        updated_at: float | None = None,
    ) -> None: ...

    def refresh_job_counters(self, job_id: str, updated_at: float) -> ScanJob: ...
    def upsert_checkpoint(self, checkpoint: ScanCheckpoint) -> None: ...
    def get_checkpoint(self, job_id: str, channel: str, target_key: str) -> ScanCheckpoint | None: ...
    def list_checkpoints(self, job_id: str, channel: str, status: str | None = None) -> list[ScanCheckpoint]: ...
    def claim_next_pending_tree_dir(self, job_id: str) -> ScanCheckpoint | None: ...
    def reset_failed_tree_dirs(self, job_id: str) -> int: ...

    def ensure_default_deferred_rules(self, dirs: tuple[str, ...], updated_at: float) -> bool: ...
    def set_dir_rule(self, dir_path: str, action: DirRuleAction, updated_at: float) -> None: ...
    def get_all_dir_rules(self) -> dict[str, DirRuleAction]: ...
    def get_directory_heatmap(
        self,
        search: str = "",
        limit: int = 200,
        hide_excluded: bool = False,
        depth: int = 0,
    ) -> list[dict]: ...

    def get_overview(self) -> dict: ...
    def query_media(
        self,
        *,
        media_kind: str = "",
        source_tag: str = "",
        dir_prefix: str = "",
        inferred_ym: str = "",
        min_size: int = 0,
        decision: str = "",
        search: str = "",
        only_effective: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> dict: ...

    def set_media_decisions(
        self,
        fs_ids: list[int],
        status: DecisionStatus,
        updated_at: float,
        primary_fs_id: int | None = None,
    ) -> int: ...

    def get_dedup_groups(self, page: int = 1, page_size: int = 50) -> dict: ...
    def get_dedup_summary(self) -> dict: ...
    def apply_auto_dedup_decisions(self, updated_at: float) -> dict: ...
    def iter_export_rows(self, scope: str = "keep") -> list[dict]: ...

    def create_archive_job(
        self,
        job_id: str,
        target_root: str,
        layout: ArchiveLayout,
        total_items: int,
        total_bytes: int,
        renamed_collisions: int,
        now_ts: float,
    ) -> ArchiveJob: ...

    def create_archive_job_with_items(
        self,
        job_id: str,
        target_root: str,
        layout: ArchiveLayout,
        total_items: int,
        total_bytes: int,
        renamed_collisions: int,
        now_ts: float,
        items: list[ArchiveItem],
    ) -> ArchiveJob: ...

    def count_archive_items(self, job_id: str) -> int: ...

    def get_archive_job(self, job_id: str) -> ArchiveJob | None: ...
    def get_latest_archive_job(self) -> ArchiveJob | None: ...
    def update_archive_job(
        self,
        job_id: str,
        *,
        status: ArchiveJobStatus | None = None,
        last_error: str | None = None,
        updated_at: float | None = None,
    ) -> None: ...

    def refresh_archive_counters(self, job_id: str, updated_at: float) -> ArchiveJob: ...
    def insert_archive_items_batch(self, items: list[ArchiveItem]) -> int: ...
    def claim_pending_archive_items(self, job_id: str, limit: int = 50) -> list[ArchiveItem]: ...
    def update_archive_items_status(self, job_id: str, updates: list[tuple[int, str, str]]) -> int: ...
    def reset_failed_archive_items(self, job_id: str) -> int: ...
    def list_failed_archive_items(self, job_id: str, limit: int = 50) -> list[ArchiveItem]: ...
    def close(self) -> None: ...
