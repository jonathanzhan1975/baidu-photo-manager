"""User-owned read-only live smoke test against real Baidu Netdisk account."""
from __future__ import annotations

import json
import os
import pathlib
import sys

if not __debug__:
    raise SystemExit("Live smoke test requires Python assertions enabled.")

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from baidu_photo_manager.adapters.baidu_cookie import BaiduCookieClient  # noqa: E402
from baidu_photo_manager.domain.classifier import classify_file  # noqa: E402


def _is_valid_image_bytes(data: bytes) -> bool:
    return (
        data.startswith(b"\xff\xd8\xff")  # JPEG
        or data.startswith(b"\x89PNG\r\n\x1a\n")  # PNG
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")  # WEBP
        or data.startswith(b"GIF8")  # GIF
    )


def main() -> int:
    creds_env = os.environ.get("BPM_LIVE_CREDS_FILE")
    creds_path = (
        pathlib.Path(creds_env).expanduser().resolve()
        if creds_env
        else (pathlib.Path.home() / ".config" / "baidu-photo-manager" / "live-smoke-creds.json")
    )
    if not creds_path.is_file():
        print(f"UNVERIFIED: credentials file missing at {creds_path}", file=sys.stderr)
        return 3

    creds = json.loads(creds_path.read_text(encoding="utf-8"))
    bduss = str(creds.get("bduss") or "").strip()
    stoken = str(creds.get("stoken") or "").strip()
    if not bduss or not stoken:
        print("UNVERIFIED: bduss or stoken empty", file=sys.stderr)
        return 3

    client = BaiduCookieClient(bduss, stoken)
    try:
        quota = client.get_quota()
        assert quota.total_bytes > 0

        photos_p1, _ = client.list_category(category=3, start=0, num=20)
        photos_p2, _ = client.list_category(category=3, start=20, num=20)
        videos, _ = client.list_category(category=1, start=0, num=20)
        root_entries, _ = client.list_dir("/", start=0, num=20)

        p1_ids = {p.fs_id for p in photos_p1}
        p2_ids = {p.fs_id for p in photos_p2}
        pagination_ok = bool(p1_ids and p2_ids and p1_ids.isdisjoint(p2_ids))

        classified_photos = [classify_file(p) for p in photos_p1]
        classified_videos = [classify_file(v) for v in videos]

        thumb_ok = False
        if classified_photos:
            first_photo = classified_photos[0]
            thumb_url = first_photo.thumb_url
            if not thumb_url:
                metas = client.get_file_metas([first_photo.fs_id])
                meta = metas.get(first_photo.fs_id)
                thumb_url = meta.thumb_url if meta else ""
            if thumb_url:
                data = client.fetch_thumbnail_bytes(thumb_url)
                thumb_ok = _is_valid_image_bytes(data)

        assert pagination_ok, "Category pagination returned empty or overlapping page 1 & page 2"
        assert len(root_entries) >= 1, "Root directory listing returned no entries"
        assert thumb_ok, "Thumbnail verification failed"

        summary = {
            "passed": True,
            "totalBytes": quota.total_bytes,
            "freeBytes": quota.free_bytes,
            "isVip": quota.is_vip,
            "samplePhotos": len(classified_photos),
            "sampleVideos": len(classified_videos),
            "sampleRootEntries": len(root_entries),
            "paginationVerified": pagination_ok,
            "thumbnailVerified": thumb_ok,
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
