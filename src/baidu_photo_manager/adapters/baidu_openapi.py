"""Reserved Baidu OpenAPI adapter stub (for future OAuth full-disk integration)."""
from __future__ import annotations

from baidu_photo_manager.domain.models import BaiduApiError, CloudFile, CopyItemResult, FileMetaResult, QuotaInfo


class BaiduOpenApiClient:
    """Placeholder implementing BaiduClientProtocol for future OAuth OpenAPI support."""

    def __init__(self, access_token: str) -> None:
        self._access_token = access_token

    def get_quota(self) -> QuotaInfo:
        raise BaiduApiError(-1, "OpenAPI adapter is reserved for future phase; use Cookie mode.")

    def list_category(self, category: int, start: int = 0, num: int = 1000) -> tuple[list[CloudFile], bool]:
        raise BaiduApiError(-1, "OpenAPI adapter is reserved for future phase; use Cookie mode.")

    def list_dir(self, dir_path: str, start: int = 0, num: int = 1000) -> tuple[list[CloudFile], bool]:
        raise BaiduApiError(-1, "OpenAPI adapter is reserved for future phase; use Cookie mode.")

    def get_file_metas(self, fs_ids: list[int]) -> dict[int, FileMetaResult]:
        raise BaiduApiError(-1, "OpenAPI adapter is reserved for future phase; use Cookie mode.")

    def fetch_thumbnail_bytes(self, url: str) -> bytes:
        raise BaiduApiError(-1, "OpenAPI adapter is reserved for future phase; use Cookie mode.")

    def create_dir(self, dir_path: str) -> bool:
        raise BaiduApiError(-1, "OpenAPI adapter is reserved for future phase; use Cookie mode.")

    def copy_files(self, specs: list[dict]) -> list[CopyItemResult]:
        raise BaiduApiError(-1, "OpenAPI adapter is reserved for future phase; use Cookie mode.")
