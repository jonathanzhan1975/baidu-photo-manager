"""Deterministic unit tests for domain parsers, classifiers, dedup, and rate limiter."""
from __future__ import annotations

import json
import pathlib

import pytest

from baidu_photo_manager.domain.classifier import classify_file, find_live_photo_pairs, infer_year_month
from baidu_photo_manager.domain.dedup import choose_primary_fs_id, dedup_key, resolve_dir_action
from baidu_photo_manager.domain.models import (
    AuthExpiredError,
    BaiduApiError,
    DirRuleAction,
    MediaKind,
    PhotoSourceTag,
    RateLimitedError,
)
from baidu_photo_manager.domain.parser import (
    is_standard_md5,
    mask_secret,
    normalize_posix_path,
    parse_category_list_response,
    parse_dir_list_response,
    parse_filemetas_response,
    parse_quota,
    redact_secrets,
)
from baidu_photo_manager.domain.rate_limit import RateLimiter
from tests.fakes import ManualClock, make_cloud_file

FIXTURES = pathlib.Path(__file__).resolve().parent.parent / "fixtures" / "baidu"


def _load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_parse_quota_and_errors():
    quota = parse_quota(_load_fixture("quota.json"))
    assert quota.total_bytes == 5497558138880
    assert quota.used_bytes == 1825361100800
    assert quota.free_bytes == quota.total_bytes - quota.used_bytes
    assert quota.is_vip is True

    with pytest.raises(AuthExpiredError):
        parse_quota(_load_fixture("error_auth_expired.json"))

    with pytest.raises(RateLimitedError):
        parse_category_list_response(_load_fixture("error_rate_limited.json"))

    with pytest.raises(BaiduApiError):
        parse_dir_list_response({"wrong": 1})


def test_parse_fixtures_and_classify_media():
    photos, has_more = parse_category_list_response(_load_fixture("categorylist_photos.json"))
    assert has_more is False
    assert len(photos) == 4
    classified_photos = [classify_file(f) for f in photos]
    by_id = {f.fs_id: f for f in classified_photos}

    assert by_id[1001].media_kind == MediaKind.PHOTO
    assert by_id[1001].source_tag == PhotoSourceTag.CAMERA_PHOTO
    assert by_id[1001].inferred_ym == "2024-05"
    assert by_id[1001].thumb_url.endswith("thumb1001_3")

    assert by_id[1002].source_tag == PhotoSourceTag.WECHAT_MEDIA
    assert by_id[1003].source_tag == PhotoSourceTag.SMALL_JUNK
    assert by_id[1004].source_tag == PhotoSourceTag.SCREENSHOT

    videos, _ = parse_category_list_response(_load_fixture("categorylist_videos.json"))
    classified_videos = [classify_file(f) for f in videos]
    v_by_id = {f.fs_id: f for f in classified_videos}
    assert v_by_id[2001].media_kind == MediaKind.VIDEO
    assert v_by_id[2001].source_tag == PhotoSourceTag.CAMERA_VIDEO
    assert v_by_id[2002].source_tag == PhotoSourceTag.WECHAT_MEDIA
    assert v_by_id[2002].md5 == ""  # "0" normalized to empty


def test_dir_list_heic_raw_live_photo_and_archive():
    items, _ = parse_dir_list_response(_load_fixture("dir_list_mixed.json"))
    classified = [classify_file(f) for f in items]
    by_id = {f.fs_id: f for f in classified}

    assert by_id[3001].is_dir is True
    assert by_id[3002].media_kind == MediaKind.PHOTO
    assert by_id[3002].ext == ".heic"
    assert by_id[3003].media_kind == MediaKind.VIDEO
    assert by_id[3003].ext == ".mov"
    assert by_id[3004].media_kind == MediaKind.PHOTO
    assert by_id[3004].ext == ".dng"
    assert not is_standard_md5(by_id[3004].md5)
    assert by_id[3005].media_kind == MediaKind.ARCHIVE_SUSPECT
    assert by_id[3005].source_tag == PhotoSourceTag.ARCHIVE_SUSPECT

    pairs = find_live_photo_pairs(classified)
    assert pairs == {3003: 3002}


def test_filemetas_and_path_helpers():
    metas = parse_filemetas_response(_load_fixture("filemetas_thumbs.json"))
    assert metas[1001].thumb_url.endswith("fresh_1001_3")
    assert normalize_posix_path("\\a\\b\\c.jpg") == "/a/b/c.jpg"
    assert infer_year_month("IMG_20221109_183000.jpg", 0, 0) == "2022-11"
    assert mask_secret("ABCDEF123456WXYZ") == "ABCD***WXYZ"
    assert "SECRET" not in redact_secrets("cookie=SECRET!", ["SECRET"])


def test_dedup_key_and_primary_selection():
    f_no_md5 = make_cloud_file(1, "/a/1.jpg", md5="")
    f_zero_md5 = make_cloud_file(2, "/a/2.jpg", md5="0")
    f_nonstd_md5 = make_cloud_file(3, "/a/3.dng", md5="slice-abc")
    f_zero_size = make_cloud_file(4, "/a/4.jpg", md5="a" * 32, size=0)
    assert dedup_key(f_no_md5) is None
    assert dedup_key(f_zero_md5) is None
    assert dedup_key(f_nonstd_md5) == "slice-abc:2000000"
    assert dedup_key(f_zero_size) is None

    f_cam = classify_file(make_cloud_file(10, "/来自：iPhone/2024/IMG_0001.JPG", md5="a" * 32, local_mtime=1700000200))
    f_wx = classify_file(make_cloud_file(11, "/微信备份/mmexport123.jpg", md5="a" * 32, local_mtime=1700000100))
    f_deep = classify_file(make_cloud_file(12, "/bak/a/b/c/IMG_0001.JPG", md5="a" * 32, local_mtime=1700000100))

    rules = {"/来自：iPhone": DirRuleAction.INCLUDE, "/微信备份": DirRuleAction.EXCLUDE}
    assert resolve_dir_action("/来自：iPhone/2024", rules) == DirRuleAction.INCLUDE
    assert choose_primary_fs_id([f_wx, f_deep, f_cam], rules) == 10

    # Without rules, camera photo beats wechat, and shallower depth wins tie
    assert choose_primary_fs_id([f_wx, f_deep, f_cam], {}) == 10


def test_rate_limiter_with_manual_clock():
    clock = ManualClock(start=1000.0)
    limiter = RateLimiter(clock, min_interval=0.5, max_interval=1.0, max_backoff=10.0, seed=42)

    assert limiter.wait_slot() == 0.0
    slept = limiter.wait_slot()
    assert 0.5 <= slept <= 1.0
    assert clock.now() == pytest.approx(1000.0 + slept)

    b1 = limiter.backoff_for_rate_limit()
    b2 = limiter.backoff_for_rate_limit()
    assert 2.0 <= b1 <= 4.0
    assert 4.0 <= b2 <= 6.0
    assert limiter.consecutive_rate_limits == 2

    limiter.record_success()
    assert limiter.consecutive_rate_limits == 0


def test_parse_quota_without_vip_type():
    q_svip = parse_quota({"errno": 0, "total": 5 * 1024**4, "used": 1 * 1024**4, "sbox_total": 0})
    assert q_svip.is_vip is True

    q_free = parse_quota({"errno": 0, "total": 2 * 1024**4, "used": 100, "sbox_total": 0})
    assert q_free.is_vip is False


def test_omitted_has_more_inferred_from_requested_num():
    sample_info = [{"fs_id": i, "path": f"/a/{i}.jpg", "server_filename": f"{i}.jpg", "size": 100, "isdir": 0} for i in range(1, 6)]
    files_full, has_more_full = parse_category_list_response({"errno": 0, "info": sample_info}, requested_num=5)
    assert len(files_full) == 5
    assert has_more_full is True

    files_tail, has_more_tail = parse_category_list_response({"errno": 0, "info": sample_info[:3]}, requested_num=5)
    assert len(files_tail) == 3
    assert has_more_tail is False

    dir_full, dir_more = parse_dir_list_response({"errno": 0, "list": sample_info}, requested_num=5)
    assert len(dir_full) == 5
    assert dir_more is True

    dir_tail, dir_end = parse_dir_list_response({"errno": 0, "list": sample_info[:2]}, requested_num=5)
    assert len(dir_tail) == 2
    assert dir_end is False
