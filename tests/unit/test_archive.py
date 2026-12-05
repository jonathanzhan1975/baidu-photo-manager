"""Unit tests for Phase 3 cloud archive planning and BaiduCookieClient copy/create_dir."""
from __future__ import annotations

import json
import pathlib
import tempfile

import httpx
import pytest

from baidu_photo_manager.adapters.baidu_cookie import BaiduCookieClient
from baidu_photo_manager.adapters.sqlite_repo import SqliteRepository
from baidu_photo_manager.adapters.thumbnail_cache import DiskThumbnailCache
from baidu_photo_manager.application.thumbnail_service import ThumbnailService
from baidu_photo_manager.domain.archive import build_archive_plan, validate_target_root
from baidu_photo_manager.domain.models import ArchiveLayout, BaiduApiError, CloudFile


def test_validate_target_root_rejects_root_and_empty():
    with pytest.raises(ValueError):
        validate_target_root("/")
    with pytest.raises(ValueError):
        validate_target_root("")
    assert validate_target_root("\\集中照片归档\\") == "/集中照片归档"


def test_build_archive_plan_layouts_collision_and_self_copy_guard():
    rows = [
        {"fs_id": 101, "path": "/设备A/IMG_001.JPG", "parent_dir": "/设备A", "filename": "IMG_001.JPG", "inferred_ym": "2024-05", "size": 1000},
        {"fs_id": 102, "path": "/设备B/img_001.jpg", "parent_dir": "/设备B", "filename": "img_001.jpg", "inferred_ym": "2024-05", "size": 2000},
        {"fs_id": 103, "path": "/老照片/x.jpg", "parent_dir": "/老照片", "filename": "x.jpg", "inferred_ym": "unknown", "size": 3000},
        # Already inside target_root -> must be filtered out
        {"fs_id": 104, "path": "/集中照片归档/2024/IMG_001.JPG", "parent_dir": "/集中照片归档/2024", "filename": "IMG_001.JPG", "inferred_ym": "2024-05", "size": 4000},
    ]

    plan_ym = build_archive_plan(rows, "/集中照片归档", ArchiveLayout.BY_YEAR_MONTH)
    assert plan_ym["total_items"] == 3
    assert plan_ym["total_bytes"] == 6000
    assert plan_ym["renamed_collisions"] == 1
    assert plan_ym["items"][0].dest_dir == "/集中照片归档/2024/2024-05"
    assert plan_ym["items"][0].target_name == "IMG_001.JPG"
    assert plan_ym["items"][1].target_name == "img_001__102.jpg"
    assert plan_ym["items"][2].dest_dir == "/集中照片归档/未识别日期"
    # Required dirs sorted shallow-to-deep
    assert plan_ym["required_dirs"][0] == "/集中照片归档"
    assert "/集中照片归档/2024" in plan_ym["required_dirs"]
    assert plan_ym["required_dirs"].index("/集中照片归档/2024") < plan_ym["required_dirs"].index("/集中照片归档/2024/2024-05")

    plan_y = build_archive_plan(rows, "/集中照片归档", ArchiveLayout.BY_YEAR)
    assert plan_y["items"][0].dest_dir == "/集中照片归档/2024"

    plan_tree = build_archive_plan(rows, "/集中照片归档", ArchiveLayout.PRESERVE_TREE)
    assert plan_tree["items"][0].dest_dir == "/集中照片归档/设备A"
    assert plan_tree["items"][1].dest_dir == "/集中照片归档/设备B"

    plan_limit = build_archive_plan(rows, "/集中照片归档", ArchiveLayout.BY_YEAR_MONTH, limit_items=1)
    assert plan_limit["total_items"] == 1


def test_baidu_cookie_client_create_dir_and_async_copy():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/api/gettemplatevariable":
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": "tok123"}})
        if request.url.path == "/api/create":
            body = request.read().decode("utf-8")
            assert "isdir=1" in body
            assert "rtype=0" in body
            return httpx.Response(200, json={"errno": -8})  # already exists treated as success
        if request.url.path == "/api/filemanager":
            assert request.url.params["opera"] == "copy"
            return httpx.Response(200, json={"errno": 0, "taskid": "9988"})
        if request.url.path == "/share/taskquery":
            assert request.url.params.get("taskid") == "9988"
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "status": "failed",
                    "task_errno": -30,
                    "list": [
                        {"from": "/a/2.jpg", "error_code": -8},
                    ],
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    client = BaiduCookieClient("bduss", "stoken", transport=httpx.MockTransport(handler))
    try:
        assert client.create_dir("/集中照片归档/2024") is True
        res = client.copy_files(
            [
                {"src_path": "/a/1.jpg", "dest_dir": "/集中照片归档/2024", "target_name": "1.jpg"},
                {"src_path": "/a/2.jpg", "dest_dir": "/集中照片归档/2024", "target_name": "2.jpg"},
            ]
        )
    finally:
        client.close()

    assert [r.status for r in res] == ["done", "skipped_existing"]
    assert any(p == "/share/taskquery" for _, p, _ in seen)


def test_baidu_cookie_client_live_success_schema_with_from_field():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/gettemplatevariable":
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": "tok123"}})
        if request.url.path == "/api/filemanager":
            return httpx.Response(200, json={"errno": 0, "taskid": "777"})
        if request.url.path == "/share/taskquery":
            assert request.url.params.get("taskid") == "777"
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "status": "success",
                    "task_errno": 0,
                    "list": [
                        {"from": "/a/new.jpg", "from_fs_id": 1, "to": "/集中照片归档/2024/2024-05/new.jpg", "to_fs_id": 2}
                    ],
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    client = BaiduCookieClient("bduss", "stoken", transport=httpx.MockTransport(handler))
    try:
        res = client.copy_files([{"src_path": "/a/new.jpg", "dest_dir": "/集中照片归档/2024/2024-05", "target_name": "new.jpg"}])
    finally:
        client.close()
    assert len(res) == 1 and res[0].status == "done"


def test_taskquery_failed_without_errno_or_unmatched_list_marks_failed():
    def handler_missing_code(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/gettemplatevariable":
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": "tok123"}})
        if request.url.path == "/api/filemanager":
            return httpx.Response(200, json={"errno": 0, "taskid": "111"})
        if request.url.path == "/share/taskquery":
            return httpx.Response(200, json={"errno": 0, "status": "failed", "list": [{"from": "/other/unrelated.jpg", "error_code": -8}]})
        raise AssertionError(f"Unexpected path: {request.url.path}")

    c1 = BaiduCookieClient("bduss", "stoken", transport=httpx.MockTransport(handler_missing_code))
    try:
        res1 = c1.copy_files([{"src_path": "/a/1.jpg", "dest_dir": "/集中照片归档/2024", "target_name": "1.jpg"}])
    finally:
        c1.close()
    assert res1[0].status == "failed"

    def handler_unmatched_30(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/gettemplatevariable":
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": "tok123"}})
        if request.url.path == "/api/filemanager":
            return httpx.Response(200, json={"errno": 0, "taskid": "222"})
        if request.url.path == "/share/taskquery":
            return httpx.Response(
                200,
                json={"errno": 0, "status": "failed", "task_errno": -30, "list": [{"from": "/unrelated/x.jpg", "error_code": -8}]},
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    c2 = BaiduCookieClient("bduss", "stoken", transport=httpx.MockTransport(handler_unmatched_30))
    try:
        res2 = c2.copy_files([{"src_path": "/a/1.jpg", "dest_dir": "/集中照片归档/2024", "target_name": "1.jpg"}])
    finally:
        c2.close()
    assert res2[0].status == "failed"


def test_thumbnail_client_isolates_cookies_blocks_http_redirect_oversize_and_html(monkeypatch):
    seen_headers: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.host == "thumbnail0.baidupcs.com" and request.url.path == "/redir":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})
        if request.url.host == "thumbnail0.baidupcs.com" and request.url.path == "/big":
            return httpx.Response(200, content=b"\xff\xd8\xff" + b"0" * (5 * 1024 * 1024 + 16))
        if request.url.host == "thumbnail0.baidupcs.com" and request.url.path == "/html":
            return httpx.Response(200, content=b"<html>error</html>")
        if request.url.host == "thumbnail0.baidupcs.com" and request.url.path == "/ok":
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0" + b"1" * 20)
        raise AssertionError(f"Unexpected request: {request.url}")

    client = BaiduCookieClient("BDUSS_SENTINEL", "STOKEN_SENTINEL", transport=httpx.MockTransport(handler))
    try:
        data = client.fetch_thumbnail_bytes("https://thumbnail0.baidupcs.com/ok")
        assert data.startswith(b"\xff\xd8\xff")
        assert all("cookie" not in {k.lower(): v for k, v in h.items()} for h in seen_headers)

        with pytest.raises(ValueError):
            client.fetch_thumbnail_bytes("http://thumbnail0.baidupcs.com/ok")
        with pytest.raises(ValueError):
            client.fetch_thumbnail_bytes("https://thumbnail0.baidupcs.com/redir")
        with pytest.raises(ValueError):
            client.fetch_thumbnail_bytes("https://thumbnail0.baidupcs.com/big")

        with tempfile.TemporaryDirectory(prefix="bpm-thumb-unit-") as td:
            repo = SqliteRepository(pathlib.Path(td) / "t.db")
            cache = DiskThumbnailCache(pathlib.Path(td) / "cache")
            try:
                repo.upsert_files_batch([
                    CloudFile(
                        fs_id=901,
                        path="/相机/a.jpg",
                        parent_dir="/相机",
                        filename="a.jpg",
                        ext=".jpg",
                        size=100,
                        md5="a" * 32,
                        category=3,
                        is_dir=False,
                        local_mtime=1,
                        server_mtime=1,
                        scan_source="tree",
                        thumb_url="https://thumbnail0.baidupcs.com/html",
                    )
                ])
                svc = ThumbnailService(repo, client, cache)
                with pytest.raises(ValueError):
                    svc.get_thumbnail(901)
                assert cache.get(901) is None
            finally:
                repo.close()
    finally:
        client.close()


def test_http_error_redacts_bdstoken_from_exception_message(monkeypatch):
    monkeypatch.setattr("baidu_photo_manager.adapters.baidu_cookie.time.sleep", lambda _s: None)
    secret_bdstoken = "BDSTOKEN_SECRET_999"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/gettemplatevariable":
            return httpx.Response(200, json={"errno": 0, "result": {"bdstoken": secret_bdstoken}})
        if request.url.path == "/api/create":
            return httpx.Response(502, text="bad gateway")
        raise AssertionError(f"Unexpected path: {request.url.path}")

    client = BaiduCookieClient("bduss", "stoken", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(BaiduApiError) as exc_info:
            client.create_dir("/集中照片归档/2024")
        assert secret_bdstoken not in str(exc_info.value)
        assert "502" in str(exc_info.value)
    finally:
        client.close()
