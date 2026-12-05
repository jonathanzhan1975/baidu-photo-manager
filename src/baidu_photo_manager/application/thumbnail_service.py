"""On-demand thumbnail proxy with local disk cache and automatic URL refresh."""
from __future__ import annotations

from baidu_photo_manager.domain.models import CloudFile
from baidu_photo_manager.domain.protocols import (
    BaiduClientProtocol,
    RepositoryProtocol,
    ThumbnailCacheProtocol,
)


def _detect_mime(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


class ThumbnailService:
    def __init__(
        self,
        repo: RepositoryProtocol,
        client: BaiduClientProtocol | None,
        cache: ThumbnailCacheProtocol,
    ) -> None:
        self._repo = repo
        self._client = client
        self._cache = cache

    def _refresh_thumb_url(self, item: CloudFile) -> str:
        assert self._client is not None
        metas = self._client.get_file_metas([item.fs_id])
        meta = metas.get(item.fs_id)
        if meta is not None and meta.thumb_url:
            self._repo.update_thumb_url(item.fs_id, meta.thumb_url)
            return meta.thumb_url

        # Live /api/filemetas may omit thumbs; fall back to parent directory listing (up to 10 pages)
        page_num = 1000
        for page_idx in range(10):
            entries, has_more = self._client.list_dir(item.parent_dir, start=page_idx * page_num, num=page_num)
            for entry in entries:
                if entry.fs_id == item.fs_id and entry.thumb_url:
                    self._repo.update_thumb_url(item.fs_id, entry.thumb_url)
                    return entry.thumb_url
            if not has_more or not entries:
                break
        return ""

    def get_thumbnail(self, fs_id: int) -> tuple[bytes, str]:
        cached = self._cache.get(fs_id)
        if cached is not None:
            cached_mime = _detect_mime(cached)
            if cached_mime:
                return cached, cached_mime

        item = self._repo.get_file_by_fs_id(fs_id)
        if item is None:
            raise LookupError(f"File fs_id={fs_id} not found in index")
        if self._client is None:
            raise RuntimeError("Baidu credentials are not configured")

        thumb_url = item.thumb_url or self._refresh_thumb_url(item)
        if not thumb_url:
            raise LookupError(f"No thumbnail available for fs_id={fs_id}")

        try:
            data = self._client.fetch_thumbnail_bytes(thumb_url)
        except Exception:
            refreshed = self._refresh_thumb_url(item)
            if not refreshed:
                raise
            data = self._client.fetch_thumbnail_bytes(refreshed)

        mime = _detect_mime(data)
        if not mime:
            raise ValueError("Invalid thumbnail image payload")
        self._cache.put(fs_id, data)
        return data, mime
