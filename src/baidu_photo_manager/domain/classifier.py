"""Phone photo, short-video, Live Photo, and archive classification heuristics."""
from __future__ import annotations

import datetime as _dt
import posixpath
import re

from .models import CloudFile, MediaKind, PhotoSourceTag

PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp",
    ".tif", ".tiff", ".gif", ".dng", ".cr2", ".cr3", ".nef",
    ".arw", ".raf", ".orf", ".rw2",
}
RAW_OR_HEIC_EXTS = {
    ".heic", ".heif", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts",
}
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz"}

_CAMERA_PHOTO_RE = re.compile(
    r"^(IMG_|DSC_?\d|PXL_|MVIMG_|BURST\d|WP_\d|C360_|PANO_|PRO_|RAW_|\d{8}_\d{6})",
    re.IGNORECASE,
)
_CAMERA_VIDEO_RE = re.compile(
    r"^(VID_|MOV_|PXL_\d|IMG_\d|\d{8}_\d{6})",
    re.IGNORECASE,
)
_SCREENSHOT_RE = re.compile(
    r"(^screenshot|^screen_shot|^screenrecording|截屏|截图)",
    re.IGNORECASE,
)
_WECHAT_RE = re.compile(
    r"(^mmexport|^wx_camera_|^microMsg|微信图片|wx_)",
    re.IGNORECASE,
)
_ARCHIVE_PHOTO_KEYWORD_RE = re.compile(
    r"(photo|pic|img|image|camera|iphone|dcim|backup|照片|相册|手机|备份|图集)",
    re.IGNORECASE,
)
_YM_FROM_NAME_RE = re.compile(r"(?<!\d)(20[0-2]\d|199\d)[-_]?(0[1-9]|1[0-2])(?:\d{2})?(?!\d)")

SMALL_PHOTO_JUNK_BYTES = 50 * 1024  # 50 KB


def infer_year_month(filename: str, local_mtime: int, server_mtime: int) -> str:
    m = _YM_FROM_NAME_RE.search(filename)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    ts = local_mtime if local_mtime > 0 else server_mtime
    if ts > 0:
        dt = _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc)
        return f"{dt.year:04d}-{dt.month:02d}"
    return "unknown"


def classify_file(file: CloudFile) -> CloudFile:
    if file.is_dir:
        file.media_kind = MediaKind.OTHER
        file.source_tag = PhotoSourceTag.OTHER
        return file

    ext = file.ext.lower()
    name = file.filename
    parent_low = file.parent_dir.lower()

    if ext in PHOTO_EXTS or (file.category == 3 and ext not in VIDEO_EXTS):
        file.media_kind = MediaKind.PHOTO
        if _SCREENSHOT_RE.search(name) or "screenshot" in parent_low or "截屏" in parent_low:
            file.source_tag = PhotoSourceTag.SCREENSHOT
        elif _WECHAT_RE.search(name) or "weixin" in parent_low or "wechat" in parent_low or "微信" in parent_low:
            file.source_tag = PhotoSourceTag.WECHAT_MEDIA
        elif file.size > 0 and file.size < SMALL_PHOTO_JUNK_BYTES and ext not in RAW_OR_HEIC_EXTS:
            file.source_tag = PhotoSourceTag.SMALL_JUNK
        elif _CAMERA_PHOTO_RE.search(name) or "dcim" in parent_low or "camera" in parent_low or "来自：" in file.parent_dir:
            file.source_tag = PhotoSourceTag.CAMERA_PHOTO
        else:
            file.source_tag = PhotoSourceTag.OTHER
    elif ext in VIDEO_EXTS or file.category == 1:
        file.media_kind = MediaKind.VIDEO
        if _WECHAT_RE.search(name) or "weixin" in parent_low or "wechat" in parent_low or "微信" in parent_low:
            file.source_tag = PhotoSourceTag.WECHAT_MEDIA
        elif _CAMERA_VIDEO_RE.search(name) or "dcim" in parent_low or "camera" in parent_low or "来自：" in file.parent_dir:
            file.source_tag = PhotoSourceTag.CAMERA_VIDEO
        else:
            file.source_tag = PhotoSourceTag.OTHER
    elif ext in ARCHIVE_EXTS and (_ARCHIVE_PHOTO_KEYWORD_RE.search(name) or _ARCHIVE_PHOTO_KEYWORD_RE.search(parent_low)):
        file.media_kind = MediaKind.ARCHIVE_SUSPECT
        file.source_tag = PhotoSourceTag.ARCHIVE_SUSPECT
    else:
        file.media_kind = MediaKind.OTHER
        file.source_tag = PhotoSourceTag.OTHER

    file.inferred_ym = infer_year_month(name, file.local_mtime, file.server_mtime)
    return file


def find_live_photo_pairs(files: list[CloudFile]) -> dict[int, int]:
    """Match .mov files to same-dir same-stem HEIC/JPG photo -> {video_fs_id: photo_fs_id}."""
    photo_index: dict[tuple[str, str], int] = {}
    still_exts = {".heic", ".heif", ".jpg", ".jpeg"}
    for f in files:
        if f.is_dir or f.media_kind != MediaKind.PHOTO:
            continue
        if f.ext.lower() not in still_exts:
            continue
        stem = posixpath.splitext(f.filename)[0].lower()
        key = (f.parent_dir, stem)
        if key not in photo_index:
            photo_index[key] = f.fs_id

    pairs: dict[int, int] = {}
    for f in files:
        if f.is_dir or f.media_kind != MediaKind.VIDEO:
            continue
        if f.ext.lower() != ".mov":
            continue
        stem = posixpath.splitext(f.filename)[0].lower()
        photo_fs_id = photo_index.get((f.parent_dir, stem))
        if photo_fs_id is not None:
            pairs[f.fs_id] = photo_fs_id
    return pairs
