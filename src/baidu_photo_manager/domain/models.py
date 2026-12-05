"""Domain data models, enums, and exception types."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class MediaKind(str, Enum):
    PHOTO = "photo"
    VIDEO = "video"
    ARCHIVE_SUSPECT = "archive_suspect"
    OTHER = "other"


class PhotoSourceTag(str, Enum):
    CAMERA_PHOTO = "camera_photo"
    CAMERA_VIDEO = "camera_video"
    LIVE_PHOTO_VIDEO = "live_photo_video"
    SCREENSHOT = "screenshot"
    WECHAT_MEDIA = "wechat_media"
    SMALL_JUNK = "small_junk"
    ARCHIVE_SUSPECT = "archive_suspect"
    OTHER = "other"


class DirRuleAction(str, Enum):
    INCLUDE = "include"
    EXCLUDE = "exclude"
    UNSET = "unset"


class DecisionStatus(str, Enum):
    PENDING = "pending"
    KEEP = "keep"
    IGNORE = "ignore"
    DUPLICATE_SKIP = "duplicate_skip"


class ScanMode(str, Enum):
    CATEGORY_FAST = "category_fast"
    TREE_DEEP = "tree_deep"
    DUAL = "dual"


class ScanJobStatus(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"


DEFAULT_DEFERRED_DIRS: tuple[str, ...] = ("/我的资源",)


class BaiduApiError(Exception):
    """Generic non-zero Baidu Netdisk API error."""

    def __init__(self, errno: int, message: str = "") -> None:
        self.errno = errno
        self.message = message or f"Baidu API error errno={errno}"
        super().__init__(self.message)


class AuthExpiredError(BaiduApiError):
    """Raised when Cookie/Token is invalid or expired (errno=-6)."""


class RateLimitedError(BaiduApiError):
    """Raised when Baidu Netdisk rate-limits requests."""


@dataclass(frozen=True, slots=True)
class QuotaInfo:
    total_bytes: int
    used_bytes: int
    free_bytes: int
    is_vip: bool = False


@dataclass(slots=True)
class CloudFile:
    fs_id: int
    path: str
    parent_dir: str
    filename: str
    ext: str
    size: int
    md5: str
    category: int
    is_dir: bool
    local_mtime: int
    server_mtime: int
    scan_source: str
    media_kind: MediaKind = MediaKind.OTHER
    source_tag: PhotoSourceTag = PhotoSourceTag.OTHER
    inferred_ym: str = ""
    thumb_url: str = ""
    paired_photo_fs_id: int | None = None


@dataclass(slots=True)
class FileMetaResult:
    fs_id: int
    thumb_url: str
    md5: str = ""
    size: int = 0


@dataclass(slots=True)
class ScanJob:
    job_id: str
    mode: ScanMode
    root_path: str
    status: ScanJobStatus
    include_videos: bool = True
    defer_my_resources: bool = True
    total_discovered: int = 0
    photos_count: int = 0
    videos_count: int = 0
    archives_count: int = 0
    dirs_scanned: int = 0
    dirs_failed: int = 0
    last_error: str = ""
    updated_at: float = 0.0


@dataclass(slots=True)
class ScanCheckpoint:
    job_id: str
    channel: str  # "category:3", "category:1", "tree"
    target_key: str  # "cursor" or directory path
    cursor: int = 0
    status: str = "pending"  # pending | done | failed
    retry_count: int = 0
    last_error: str = ""


@dataclass(slots=True)
class DedupGroup:
    dedup_key: str
    md5: str
    size: int
    count: int
    wasted_bytes: int
    primary_fs_id: int
    items: list[dict] = field(default_factory=list)


class ArchiveLayout(str, Enum):
    BY_YEAR_MONTH = "by_year_month"
    BY_YEAR = "by_year"
    PRESERVE_TREE = "preserve_tree"


class ArchiveJobStatus(str, Enum):
    PLANNED = "planned"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"


@dataclass(slots=True)
class CopyItemResult:
    src_path: str
    status: str  # done | skipped_existing | failed
    errno: int = 0
    message: str = ""


@dataclass(slots=True)
class ArchiveItem:
    job_id: str
    fs_id: int
    src_path: str
    dest_dir: str
    target_name: str
    size: int
    status: str = "pending"  # pending | done | skipped_existing | failed
    retries: int = 0
    last_error: str = ""


@dataclass(slots=True)
class ArchiveJob:
    job_id: str
    target_root: str
    layout: ArchiveLayout
    status: ArchiveJobStatus
    total_items: int
    total_bytes: int
    done_items: int = 0
    skipped_existing_items: int = 0
    failed_items: int = 0
    renamed_collisions: int = 0
    last_error: str = ""
    updated_at: float = 0.0
