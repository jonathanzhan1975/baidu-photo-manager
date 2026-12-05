"""Gate 5 (api-ui-e2e): real FastAPI + Uvicorn E2E flow, restart persistence, and frontend API contract."""
from __future__ import annotations

import csv
import io
import json
import os
import pathlib
import re
import socket
import sys
import tempfile
import threading
import time

import httpx
import uvicorn

if not __debug__:
    raise SystemExit("API/UI E2E gate requires Python assertions enabled.")

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from baidu_photo_manager import __version__  # noqa: E402
from baidu_photo_manager.domain.models import QuotaInfo  # noqa: E402
from baidu_photo_manager.web.app import create_app  # noqa: E402
from tests.fakes import TINY_PNG_BYTES, FakeBaiduClient, ManualClock, make_cloud_file  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class RunningServer:
    def __init__(self, app, port: int) -> None:
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.port = port
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        base = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                r = httpx.get(f"{base}/api/health", timeout=0.5)
                if r.status_code == 200:
                    return base
            except Exception:
                pass
            time.sleep(0.05)
        raise RuntimeError("Uvicorn test server failed to start within 10s")

    def __exit__(self, *_args) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10.0)


def _build_fake_dataset() -> tuple[list, set[int]]:
    dup_md5 = "1234567890abcdef1234567890abcdef"
    files = [
        make_cloud_file(1, "/来自：iPhone", is_dir=True),
        make_cloud_file(2, "/来自：iPhone/2024年旅行", is_dir=True),
        make_cloud_file(3, "/微信备份", is_dir=True),
        make_cloud_file(4, "/软件资料", is_dir=True),
        make_cloud_file(5, "/软件资料/图标", is_dir=True),
        # Camera photos + duplicate in WeChat dir
        make_cloud_file(101, "/来自：iPhone/2024年旅行/IMG_20240501_100000.JPG", size=3_200_000, md5=dup_md5, category=3),
        make_cloud_file(102, "/微信备份/mmexport1714560100.jpg", size=3_200_000, md5=dup_md5, category=3),
        # Screenshot
        make_cloud_file(103, "/来自：iPhone/2024年旅行/Screenshot_20240501.png", size=850_000, md5="a" * 32, category=3),
        # Small junk icon
        make_cloud_file(104, "/软件资料/图标/app_icon.png", size=12_000, md5="b" * 32, category=3),
        # Video
        make_cloud_file(201, "/来自：iPhone/2024年旅行/VID_20240501_110000.MP4", size=25_000_000, md5="c" * 32, category=1),
        # Missed by category API: HEIC + Live Photo MOV + archive zip
        make_cloud_file(301, "/来自：iPhone/2024年旅行/IMG_20240502_090000.HEIC", size=2_100_000, md5="d" * 32, category=6),
        make_cloud_file(302, "/来自：iPhone/2024年旅行/IMG_20240502_090000.MOV", size=3_400_000, md5="e" * 32, category=6),
        make_cloud_file(303, "/微信备份/老手机照片备份.zip", size=400_000_000, md5="f" * 32, category=6),
        # Deferred /我的资源 items (one in excluded subfolder, one in regular subfolder)
        make_cloud_file(6, "/我的资源", is_dir=True),
        make_cloud_file(7, "/我的资源/示例网课合集", is_dir=True),
        make_cloud_file(8, "/我的资源/学习笔记", is_dir=True),
        make_cloud_file(401, "/我的资源/示例网课合集/q1.mp4", size=50_000_000, md5="1" * 32, category=1),
        make_cloud_file(402, "/我的资源/学习笔记/note.jpg", size=1_500_000, md5="2" * 32, category=3),
    ]
    cat_ids = {101, 102, 103, 104, 201, 401, 402}
    return files, cat_ids


def _verify_frontend_contract(client: httpx.Client) -> None:
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "百度网盘照片与短视频集中管理台" in r_index.text

    r_css = client.get("/static/styles.css")
    assert r_css.status_code == 200

    r_js = client.get("/static/app.js")
    assert r_js.status_code == 200
    js_text = r_js.text

    openapi = client.get("/openapi.json").json()
    assert openapi["info"]["version"] == __version__
    openapi_paths = set(openapi["paths"].keys())
    # Normalize parameterized OpenAPI path e.g. /api/thumbnail/{fs_id} -> regex
    path_patterns = [
        re.compile("^" + re.sub(r"\{[^}]+\}", r"[^/?]+", p) + "$")
        for p in openapi_paths
    ]

    refs = re.findall(r"""[`"'](/api/[a-zA-Z0-9_/${}-]+)(?:\?[^`"']*)?[`"']""", js_text)
    assert len(refs) >= 12, f"Expected >= 12 API calls in app.js, found {len(refs)}"
    for ref in refs:
        normalized = re.sub(r"\$\{[^}]+\}", "123", ref)
        assert any(pat.match(normalized) for pat in path_patterns), (
            f"Frontend API path '{ref}' missing from FastAPI OpenAPI schema: {sorted(openapi_paths)}"
        )


def run_e2e() -> dict:
    bduss_secret = "BDUSS_SECRET_SENTINEL_E2E_987654"
    stoken_secret = "STOKEN_SECRET_SENTINEL_E2E_123456"
    files, cat_ids = _build_fake_dataset()
    fake_client = FakeBaiduClient(
        files=files,
        quota=QuotaInfo(total_bytes=5 * 1024**4, used_bytes=1 * 1024**4, free_bytes=4 * 1024**4, is_vip=True),
        category_only_ids=cat_ids,
    )

    with tempfile.TemporaryDirectory(prefix="bpm-e2e-") as td:
        data_dir = pathlib.Path(td) / "data"

        app1 = create_app(
            data_dir,
            client_factory=lambda _b, _s: fake_client,
            clock=ManualClock(),
            min_interval=0.0,
            max_interval=0.0,
            page_size=3,
            rng_seed=1,
        )
        with RunningServer(app1, _free_port()) as base:
            with httpx.Client(base_url=base, timeout=10.0) as http:
                _verify_frontend_contract(http)

                # Save & verify masked credentials
                r_save = http.post("/api/config/credentials", json={"bduss": bduss_secret, "stoken": stoken_secret})
                assert r_save.status_code == 200
                assert bduss_secret not in r_save.text and stoken_secret not in r_save.text
                assert r_save.json()["configured"] is True

                r_conn = http.post("/api/config/test")
                assert r_conn.status_code == 200
                assert r_conn.json()["connected"] is True and r_conn.json()["is_vip"] is True

                # Start dual scan and poll until complete
                r_start = http.post("/api/scan/start", json={"mode": "dual", "root_path": "/", "include_videos": True})
                assert r_start.status_code == 200
                deadline = time.time() + 10.0
                job_status = None
                while time.time() < deadline:
                    st = http.get("/api/scan/status").json()
                    if not st["running"] and st["job"] and st["job"]["status"] == "completed":
                        job_status = st["job"]
                        break
                    time.sleep(0.05)
                assert job_status is not None, "Scan did not complete in time"
                assert job_status["total_discovered"] == 8

                # Directory heatmap & exclude junk dir + verify depth rollup & hide_excluded
                dirs = http.get("/api/directories").json()["items"]
                assert len(dirs) >= 3
                r_ex = http.post("/api/directories/rule", json={"dir_path": "/软件资料/图标", "action": "exclude"})
                assert r_ex.status_code == 200
                http.post("/api/directories/rule", json={"dir_path": "/来自：iPhone/2024年旅行", "action": "include"})

                dirs_hidden = http.get("/api/directories", params={"hide_excluded": True, "depth": 2}).json()["items"]
                assert all(d["dir_path"] != "/软件资料/图标" for d in dirs_hidden)
                assert any(d["dir_path"] == "/来自：iPhone/2024年旅行" for d in dirs_hidden)

                ov = http.get("/api/overview").json()
                assert ov["total_media"] == 8
                assert ov["live_photos_count"] == 1
                assert ov["excluded_or_skipped_count"] == 1
                assert ov["effective_keep_count"] == 7

                # Filter media variants
                assert http.get("/api/media", params={"media_kind": "photo"}).json()["total"] == 5
                assert http.get("/api/media", params={"media_kind": "video"}).json()["total"] == 2
                assert http.get("/api/media", params={"source_tag": "live_photo_video"}).json()["total"] == 1
                assert http.get("/api/media", params={"source_tag": "screenshot"}).json()["total"] == 1
                assert http.get("/api/media", params={"media_kind": "archive_suspect"}).json()["total"] == 1

                # Dedup analyze + apply auto + manual override
                dedup_sum = http.post("/api/dedup/analyze").json()
                assert dedup_sum["group_count"] == 1
                auto_res = http.post("/api/dedup/apply-auto").json()
                assert auto_res["duplicates_skipped"] == 1
                assert auto_res["overview"]["effective_keep_count"] == 6

                # Override screenshot to ignore
                r_dec = http.post("/api/media/decision", json={"fs_ids": [103], "status": "ignore"})
                assert r_dec.status_code == 200
                ov_after = http.get("/api/overview").json()
                assert ov_after["effective_keep_count"] == 5

                # Thumbnail proxy + disk cache check + no secret leak
                fetches_before = len(fake_client.thumb_fetches)
                t1 = http.get("/api/thumbnail/101")
                assert t1.status_code == 200
                assert t1.content == TINY_PNG_BYTES
                assert len(fake_client.thumb_fetches) == fetches_before + 1
                t2 = http.get("/api/thumbnail/101")
                assert t2.status_code == 200
                assert t2.content == TINY_PNG_BYTES
                assert len(fake_client.thumb_fetches) == fetches_before + 1  # served from cache

                # Export UTF-8 BOM CSV & JSON
                csv_resp = http.get("/api/export", params={"format": "csv", "scope": "keep"})
                assert csv_resp.status_code == 200
                assert csv_resp.content.startswith(b"\xef\xbb\xbf")
                csv_text = csv_resp.content.decode("utf-8-sig")
                assert bduss_secret not in csv_text and stoken_secret not in csv_text
                csv_rows = list(csv.DictReader(io.StringIO(csv_text)))
                assert len(csv_rows) == 5
                assert any("来自：iPhone" in r["path"] for r in csv_rows)

                json_resp = http.get("/api/export", params={"format": "json", "scope": "keep"})
                assert json_resp.status_code == 200
                assert bduss_secret not in json_resp.text and stoken_secret not in json_resp.text
                json_data = json_resp.json()
                assert json_data["total"] == 5

                # Exclude /我的资源/示例网课合集, then trigger Phase 2 scan of /我的资源
                http.post("/api/directories/rule", json={"dir_path": "/我的资源/示例网课合集", "action": "exclude"})
                r_myres = http.post("/api/scan/my-resources")
                assert r_myres.status_code == 200
                deadline2 = time.time() + 10.0
                job2 = None
                while time.time() < deadline2:
                    st2 = http.get("/api/scan/status").json()
                    if not st2["running"] and st2["job"] and st2["job"]["job_id"] == r_myres.json()["job_id"] and st2["job"]["status"] == "completed":
                        job2 = st2["job"]
                        break
                    time.sleep(0.05)
                assert job2 is not None, "My-resources scan did not complete"
                # /我的资源/学习笔记 scanned (402), /我的资源/示例网课合集 skipped (401 not added)
                ov_final = http.get("/api/overview").json()
                assert ov_final["total_media"] == 9
                assert ov_final["effective_keep_count"] == 6

                # Phase 3: dry-run preview + cloud copy archive + polling
                r_prev = http.post(
                    "/api/archive/preview",
                    json={"target_root": "/集中照片归档", "layout": "by_year_month", "limit_items": 0},
                )
                assert r_prev.status_code == 200
                assert r_prev.json()["total_items"] == 6
                assert len(fake_client.copied_records) == 0

                r_arch = http.post(
                    "/api/archive/start",
                    json={"target_root": "/集中照片归档", "layout": "by_year_month", "limit_items": 0, "batch_size": 3},
                )
                assert r_arch.status_code == 200
                arch_job_id = r_arch.json()["job_id"]
                deadline3 = time.time() + 10.0
                arch_job = None
                while time.time() < deadline3:
                    ast = http.get("/api/archive/status").json()
                    if not ast["running"] and ast["job"] and ast["job"]["job_id"] == arch_job_id and ast["job"]["status"] == "completed":
                        arch_job = ast["job"]
                        break
                    time.sleep(0.05)
                assert arch_job is not None, "Archive job did not complete"
                assert arch_job["done_items"] == 6
                assert len(fake_client.copied_records) == 6

        # Restart persistence check with brand new app & server on same data_dir
        app2 = create_app(
            data_dir,
            client_factory=lambda _b, _s: fake_client,
            clock=ManualClock(),
            min_interval=0.0,
            max_interval=0.0,
            page_size=3,
        )
        with RunningServer(app2, _free_port()) as base2:
            with httpx.Client(base_url=base2, timeout=10.0) as http2:
                cfg2 = http2.get("/api/config/status").json()
                assert cfg2["configured"] is True
                ov2 = http2.get("/api/overview").json()
                assert ov2["total_media"] == 9
                assert ov2["effective_keep_count"] == 6
                dirs2 = http2.get("/api/directories").json()["items"]
                icon_dir = next(d for d in dirs2 if d["dir_path"] == "/软件资料/图标")
                assert icon_dir["effective_action"] == "exclude"
                ast2 = http2.get("/api/archive/status").json()
                assert ast2["job"] is not None and ast2["job"]["done_items"] == 6

    return {
        "passed": True,
        "scanAndStatsFlow": True,
        "dirRulesAndDedupFlow": True,
        "thumbnailProxySafe": True,
        "exportUtf8Verified": True,
        "restartPersistenceVerified": True,
        "frontendContractVerified": True,
    }


def main() -> int:
    result = run_e2e()
    ev_dir = os.environ.get("BPM_EVIDENCE_DIR")
    if ev_dir:
        out = pathlib.Path(ev_dir) / "api-ui-e2e-results.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
