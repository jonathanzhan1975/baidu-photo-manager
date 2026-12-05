"""Gate 4 (scanner-fault): dual-channel recall, fault injection resume, and 150k SQLite performance budget."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time

if not __debug__:
    raise SystemExit("Scanner fault gate requires Python assertions enabled.")

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from baidu_photo_manager.adapters.sqlite_repo import SqliteRepository  # noqa: E402
from baidu_photo_manager.application.archiver import ArchiveService  # noqa: E402
from baidu_photo_manager.application.scanner import ScanService  # noqa: E402
from baidu_photo_manager.domain.classifier import classify_file  # noqa: E402
from baidu_photo_manager.domain.models import (  # noqa: E402
    ArchiveJobStatus,
    ArchiveLayout,
    DirRuleAction,
    MediaKind,
    PhotoSourceTag,
    QuotaInfo,
    ScanJobStatus,
    ScanMode,
)
from tests.fakes import FakeBaiduClient, FaultRule, ManualClock, make_cloud_file  # noqa: E402


def _p95_ms(samples_sec: list[float]) -> float:
    ordered = sorted(samples_sec)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))
    return ordered[idx] * 1000.0


def test_dual_channel_recall() -> None:
    files = [
        make_cloud_file(1, "/相册", is_dir=True),
        make_cloud_file(2, "/旧备份", is_dir=True),
        make_cloud_file(101, "/相册/IMG_20240101_120000.JPG", md5="a" * 32, category=3),
        make_cloud_file(102, "/相册/VID_20240101_120100.MP4", md5="b" * 32, category=1, size=20_000_000),
        # Missed by categorylist, only found via tree_deep
        make_cloud_file(103, "/相册/IMG_20240102_090000.HEIC", md5="c" * 32, category=6),
        make_cloud_file(104, "/相册/IMG_20240102_090000.MOV", md5="d" * 32, category=6, size=3_500_000),
        make_cloud_file(105, "/相册/RAW_20240103.DNG", md5="e" * 32, category=6, size=28_000_000),
        make_cloud_file(106, "/旧备份/手机照片归档.zip", md5="f" * 32, category=6, size=300_000_000),
    ]
    client = FakeBaiduClient(files=files, category_only_ids={101, 102})
    clock = ManualClock()

    with tempfile.TemporaryDirectory(prefix="bpm-dual-") as td:
        repo = SqliteRepository(pathlib.Path(td) / "index.db")
        try:
            svc = ScanService(repo, client, clock=clock, page_size=2, rng_seed=1)
            job = svc.start_scan(ScanMode.DUAL, root_path="/", include_videos=True)
            assert job.status == ScanJobStatus.COMPLETED
            assert job.photos_count == 3  # 101, 103, 105
            assert job.videos_count == 2  # 102, 104
            assert job.archives_count == 1  # 106
            assert job.total_discovered == 6

            mov = repo.get_file_by_fs_id(104)
            assert mov is not None
            assert mov.paired_photo_fs_id == 103
            assert mov.source_tag == PhotoSourceTag.LIVE_PHOTO_VIDEO
        finally:
            repo.close()


def test_rate_limit_pause_and_resume() -> None:
    files = [
        make_cloud_file(i, f"/相机/IMG_2024050{i}.JPG", md5=f"{i:032x}", category=3)
        for i in range(1, 7)
    ]

    with tempfile.TemporaryDirectory(prefix="bpm-rl-") as td:
        # Baseline without faults
        base_repo = SqliteRepository(pathlib.Path(td) / "base.db")
        try:
            base_svc = ScanService(base_repo, FakeBaiduClient(files=files), clock=ManualClock(), page_size=2, rng_seed=7)
            base_job = base_svc.start_scan(ScanMode.CATEGORY_FAST, include_videos=False)
            assert base_job.total_discovered == 6
        finally:
            base_repo.close()

        # Faulty run pausing on page 2 (start=2)
        fault_client = FakeBaiduClient(files=files)
        fault_client.inject_fault("category:3", "start=2", FaultRule(kind="rate_limit", remaining=10))
        repo = SqliteRepository(pathlib.Path(td) / "fault.db")
        try:
            svc = ScanService(
                repo,
                fault_client,
                clock=ManualClock(),
                page_size=2,
                max_rate_limit_retries=2,
                rng_seed=7,
            )
            paused_job = svc.start_scan(ScanMode.CATEGORY_FAST, include_videos=False, job_id="rl-job")
            assert paused_job.status == ScanJobStatus.PAUSED
            ckpt = repo.get_checkpoint("rl-job", "category:3", "cursor")
            assert ckpt is not None and ckpt.cursor == 2 and ckpt.status == "pending"

            # Clear fault and resume
            fault_client._faults.clear()
            resumed = svc.resume_job("rl-job")
            assert resumed.status == ScanJobStatus.COMPLETED
            assert resumed.total_discovered == 6
        finally:
            repo.close()


def test_auth_expired_tree_resume_skips_done_dirs() -> None:
    files = [
        make_cloud_file(1, "/相册", is_dir=True),
        make_cloud_file(2, "/相册/子目录A", is_dir=True),
        make_cloud_file(3, "/相册/子目录B", is_dir=True),
        make_cloud_file(11, "/相册/子目录A/IMG_1.JPG", md5="1" * 32, category=3),
        make_cloud_file(12, "/相册/子目录B/IMG_2.JPG", md5="2" * 32, category=3),
    ]
    client = FakeBaiduClient(files=files)
    client.inject_fault("tree", "/相册/子目录B", FaultRule(kind="auth_expired", remaining=1))

    with tempfile.TemporaryDirectory(prefix="bpm-auth-") as td:
        repo = SqliteRepository(pathlib.Path(td) / "auth.db")
        try:
            svc = ScanService(repo, client, clock=ManualClock(), page_size=50, rng_seed=3)
            job = svc.start_scan(ScanMode.TREE_DEEP, root_path="/", job_id="auth-job")
            assert job.status == ScanJobStatus.PAUSED
            assert repo.get_checkpoint("auth-job", "tree", "/相册").status == "done"
            assert repo.get_checkpoint("auth-job", "tree", "/相册/子目录A").status == "done"
            assert repo.get_checkpoint("auth-job", "tree", "/相册/子目录B").status == "pending"

            client.auth_valid = True
            calls_before = len(client.list_dir_calls)
            resumed = svc.resume_job("auth-job")
            assert resumed.status == ScanJobStatus.COMPLETED
            assert resumed.total_discovered == 2
            new_dirs_called = [d for d, _, _ in client.list_dir_calls[calls_before:]]
            assert "/相册/子目录A" not in new_dirs_called
            assert new_dirs_called == ["/相册/子目录B"]
        finally:
            repo.close()


def test_failed_dir_retry_and_crash_recovery() -> None:
    files = [
        make_cloud_file(1, "/好目录", is_dir=True),
        make_cloud_file(2, "/坏目录", is_dir=True),
        make_cloud_file(3, "/崩溃目录", is_dir=True),
        make_cloud_file(11, "/好目录/IMG_10.JPG", md5="1" * 32, category=3),
        make_cloud_file(12, "/坏目录/IMG_11.JPG", md5="2" * 32, category=3),
        make_cloud_file(13, "/崩溃目录/IMG_12.JPG", md5="3" * 32, category=3),
    ]
    client = FakeBaiduClient(files=files)
    client.inject_fault("tree", "/坏目录", FaultRule(kind="api_error", remaining=1, errno=999, message="dir error"))
    client.inject_fault("tree", "/崩溃目录", FaultRule(kind="crash", remaining=1, message="simulated crash"))

    with tempfile.TemporaryDirectory(prefix="bpm-crash-") as td:
        db_path = pathlib.Path(td) / "crash.db"
        repo1 = SqliteRepository(db_path)
        try:
            svc1 = ScanService(repo1, client, clock=ManualClock(), page_size=50, rng_seed=5)
            try:
                svc1.start_scan(ScanMode.TREE_DEEP, root_path="/", job_id="crash-job")
                raise AssertionError("Expected simulated crash RuntimeError")
            except RuntimeError as exc:
                assert "simulated crash" in str(exc)
        finally:
            repo1.close()

        # Reopen DB with brand new instances
        repo2 = SqliteRepository(db_path)
        try:
            svc2 = ScanService(repo2, client, clock=ManualClock(), page_size=50, rng_seed=5)
            job = svc2.resume_job("crash-job")
            assert job.status == ScanJobStatus.COMPLETED
            assert job.dirs_failed == 1
            assert job.total_discovered == 2  # /好目录 and /崩溃目录 recovered

            retried = svc2.retry_failed_dirs("crash-job")
            assert retried.status == ScanJobStatus.COMPLETED
            assert retried.dirs_failed == 0
            assert retried.total_discovered == 3
        finally:
            repo2.close()


def test_scale_150k_performance_budget() -> dict:
    total_rows = 150_000
    num_dirs = 500
    unique_md5_pool = int(total_rows * 0.8)  # ~20% duplicates across directories

    batch: list = []
    for i in range(1, total_rows + 1):
        d_idx = i % num_dirs
        is_vid = (i % 10 == 0)
        ext = "MP4" if is_vid else "JPG"
        prefix = "VID" if is_vid else ("Screenshot" if i % 25 == 0 else "IMG")
        md5_id = i if i <= unique_md5_pool else (i % 30_000) + 1
        cf = make_cloud_file(
            i,
            f"/相册根目录/设备_{d_idx // 25}/目录_{d_idx:03d}/{prefix}_202405_{(i % 28) + 1:02d}_{i}.{ext}",
            size=2_500_000 if not is_vid else 18_000_000,
            md5=f"{md5_id:032x}",
            category=1 if is_vid else 3,
            server_mtime=1_700_000_000 + i,
            local_mtime=1_700_000_000 + i,
        )
        batch.append(classify_file(cf))

    with tempfile.TemporaryDirectory(prefix="bpm-150k-") as td:
        db_path = pathlib.Path(td) / "scale150k.db"
        repo = SqliteRepository(db_path)
        try:
            t0 = time.perf_counter()
            inserted = repo.upsert_files_batch(batch)
            insert_sec = time.perf_counter() - t0
            assert inserted == total_rows
            throughput = total_rows / insert_sec
            assert throughput >= 20_000, f"Insert throughput too low: {throughput:.0f} rows/s"
            assert insert_sec < 8.0, f"150k insert took {insert_sec:.2f}s (> 8s budget)"

            heatmap_times = []
            for _ in range(10):
                s = time.perf_counter()
                hm = repo.get_directory_heatmap(limit=200)
                heatmap_times.append(time.perf_counter() - s)
                assert len(hm) == 200
            heatmap_p95 = _p95_ms(heatmap_times)
            assert heatmap_p95 < 500.0, f"Heatmap P95 {heatmap_p95:.1f}ms >= 500ms"

            dedup_times = []
            for _ in range(5):
                s = time.perf_counter()
                dg = repo.get_dedup_groups(page=1, page_size=50)
                dedup_times.append(time.perf_counter() - s)
                assert dg["summary"]["group_count"] > 10_000
            dedup_p95 = _p95_ms(dedup_times)
            assert dedup_p95 < 800.0, f"Dedup P95 {dedup_p95:.1f}ms >= 800ms"

            filter_times = []
            for _ in range(10):
                s = time.perf_counter()
                res = repo.query_media(media_kind="photo", min_size=100_000, search="IMG_", page=1, page_size=50)
                filter_times.append(time.perf_counter() - s)
                assert len(res["items"]) == 50
            filter_p95 = _p95_ms(filter_times)
            assert filter_p95 < 300.0, f"Filter query P95 {filter_p95:.1f}ms >= 300ms"
        finally:
            repo.close()

        total_bytes = sum(
            p.stat().st_size
            for p in pathlib.Path(td).glob("scale150k.db*")
            if p.is_file()
        )
        size_mb = total_bytes / (1024 * 1024)
        assert size_mb < 100.0, f"SQLite DB size {size_mb:.1f}MB >= 100MB"

        return {
            "rows": total_rows,
            "insertSec": round(insert_sec, 3),
            "insertRowsPerSec": round(throughput, 1),
            "heatmapP95Ms": round(heatmap_p95, 2),
            "dedupP95Ms": round(dedup_p95, 2),
            "filterP95Ms": round(filter_p95, 2),
            "dbSizeMb": round(size_mb, 2),
        }


def test_exclude_skip_defer_and_dedup() -> None:
    dup_md5 = "a1b2c3d4" * 4
    files = [
        make_cloud_file(1, "/相机", is_dir=True),
        make_cloud_file(2, "/垃圾缓存", is_dir=True),
        make_cloud_file(3, "/垃圾缓存/深层子目录", is_dir=True),
        make_cloud_file(4, "/我的资源", is_dir=True),
        make_cloud_file(5, "/我的资源/示例网课合集", is_dir=True),
        make_cloud_file(6, "/我的资源/个人留档", is_dir=True),
        make_cloud_file(101, "/相机/IMG_1.JPG", md5=dup_md5, category=3),
        make_cloud_file(102, "/垃圾缓存/深层子目录/cache.jpg", md5=dup_md5, category=3),
        make_cloud_file(103, "/我的资源/示例网课合集/lesson1.mp4", md5=dup_md5, category=1, size=20_000_000),
        make_cloud_file(104, "/我的资源/个人留档/keep.jpg", md5="f" * 32, category=3),
    ]
    client = FakeBaiduClient(files=files)
    clock = ManualClock()

    with tempfile.TemporaryDirectory(prefix="bpm-excl-") as td:
        repo = SqliteRepository(pathlib.Path(td) / "excl.db")
        try:
            # Exclude /垃圾缓存 and /我的资源/示例网课合集 before scanning
            repo.set_dir_rule("/垃圾缓存", DirRuleAction.EXCLUDE, 1.0)
            repo.set_dir_rule("/我的资源/示例网课合集", DirRuleAction.EXCLUDE, 1.0)

            svc = ScanService(repo, client, clock=clock, page_size=50, rng_seed=2)
            # Phase 1: default defer_my_resources=True skips both /垃圾缓存 and /我的资源
            job1 = svc.start_scan(ScanMode.DUAL, root_path="/", include_videos=True, defer_my_resources=True)
            assert job1.status == ScanJobStatus.COMPLETED
            called_dirs = [d for d, _, _ in client.list_dir_calls]
            assert "/垃圾缓存" not in called_dirs
            assert "/垃圾缓存/深层子目录" not in called_dirs
            assert "/我的资源" not in called_dirs
            assert repo.get_file_by_fs_id(101) is not None
            assert repo.get_file_by_fs_id(102) is None
            assert repo.get_file_by_fs_id(103) is None
            assert repo.get_file_by_fs_id(104) is None

            # Phase 2: unlock /我的资源 and scan with defer_my_resources=False; /我的资源/示例网课合集 stays skipped
            repo.set_dir_rule("/我的资源", DirRuleAction.UNSET, 2.0)
            client.list_dir_calls.clear()
            job2 = svc.start_scan(
                ScanMode.TREE_DEEP,
                root_path="/我的资源",
                include_videos=True,
                defer_my_resources=False,
            )
            assert job2.status == ScanJobStatus.COMPLETED
            called_dirs_2 = [d for d, _, _ in client.list_dir_calls]
            assert "/我的资源/示例网课合集" not in called_dirs_2
            assert "/我的资源/个人留档" in called_dirs_2
            assert repo.get_file_by_fs_id(104) is not None
            assert repo.get_file_by_fs_id(103) is None

            # Verify dedup ignores files inside excluded directories
            repo.upsert_files_batch([
                classify_file(make_cloud_file(105, "/垃圾缓存/dup.jpg", md5=dup_md5, category=3)),
            ])
            dedup_sum = repo.get_dedup_summary()
            assert dedup_sum["group_count"] == 0, f"Excluded file leaked into dedup: {dedup_sum}"
            assert repo.get_dedup_groups()["groups"] == []
            auto_res = repo.apply_auto_dedup_decisions(3.0)
            assert auto_res["groups_processed"] == 0
        finally:
            repo.close()


def test_archive_copy_fault_resume() -> None:
    files = [
        classify_file(make_cloud_file(101, "/相机/IMG_20240501_1.JPG", size=1_000_000, md5="a" * 32, category=3)),
        classify_file(make_cloud_file(102, "/相机/IMG_20240501_2.JPG", size=2_000_000, md5="b" * 32, category=3)),
        classify_file(make_cloud_file(103, "/相机/IMG_20240601_3.JPG", size=3_000_000, md5="c" * 32, category=3)),
    ]
    client = FakeBaiduClient(files=files)
    clock = ManualClock()

    with tempfile.TemporaryDirectory(prefix="bpm-arch-") as td:
        repo = SqliteRepository(pathlib.Path(td) / "arch.db")
        try:
            repo.upsert_files_batch(files)

            # 1. Dry-run preview makes zero write calls
            arch = ArchiveService(repo, client, clock=clock, batch_size=2, max_rate_limit_retries=1, rng_seed=4)
            prev = arch.preview_plan("/集中照片归档", ArchiveLayout.BY_YEAR_MONTH)
            assert prev["total_items"] == 3
            assert client.created_dirs == [] and client.copied_records == []

            # 2. Insufficient quota blocks start_archive
            low_client = FakeBaiduClient(
                files=files,
                quota=QuotaInfo(total_bytes=10_000_000, used_bytes=9_000_000, free_bytes=1_000_000, is_vip=True),
            )
            try:
                ArchiveService(repo, low_client, clock=clock).start_archive("/集中照片归档")
                raise AssertionError("Expected ValueError for insufficient cloud space")
            except ValueError as exc:
                assert "剩余空间不足" in str(exc)

            # 3. Rate limit on 2nd copy batch + partial failure on fs_id 103
            client.inject_fault("archive_copy", "src=/相机/IMG_20240601_3.JPG", FaultRule(kind="rate_limit", remaining=5))
            client.partial_fail_paths.add("/相机/IMG_20240601_3.JPG")
            job_paused = arch.start_archive("/集中照片归档", ArchiveLayout.BY_YEAR_MONTH, job_id="arch-fault-1")
            assert job_paused.status == ArchiveJobStatus.PAUSED
            assert job_paused.done_items == 2  # first batch (101, 102) succeeded

            # 4. Resume completes remaining batch; 103 marked failed without repeating 101/102
            client._faults.clear()
            copies_before_resume = len(client.copied_records)
            job_done = arch.resume_archive("arch-fault-1")
            assert job_done.status == ArchiveJobStatus.COMPLETED_WITH_ERRORS
            assert "重试失败项" in job_done.last_error
            assert job_done.done_items == 2
            assert job_done.failed_items == 1
            assert len(client.copied_records) == copies_before_resume  # 101/102 were NOT re-copied

            # 5. Retry failed recovers 103
            client.partial_fail_paths.clear()
            job_retried = arch.retry_failed("arch-fault-1")
            assert job_retried.status == ArchiveJobStatus.COMPLETED
            assert job_retried.done_items == 3
            assert job_retried.failed_items == 0

            # 6. Circuit breaker pauses after max_consecutive_failed_batches full-failed batches
            files_cb = [
                classify_file(make_cloud_file(201, "/相机/IMG_20240701_1.JPG", size=1000, md5="1" * 32, category=3)),
                classify_file(make_cloud_file(202, "/相机/IMG_20240701_2.JPG", size=1000, md5="2" * 32, category=3)),
                classify_file(make_cloud_file(203, "/相机/IMG_20240701_3.JPG", size=1000, md5="3" * 32, category=3)),
                classify_file(make_cloud_file(204, "/相机/IMG_20240701_4.JPG", size=1000, md5="4" * 32, category=3)),
            ]
            repo.upsert_files_batch(files_cb)
            for fid in (201, 202, 203, 204):
                client.partial_fail_paths.add(f"/相机/IMG_20240701_{fid - 200}.JPG")
            arch_cb = ArchiveService(
                repo,
                client,
                clock=clock,
                batch_size=1,
                max_rate_limit_retries=1,
                max_consecutive_failed_batches=3,
                rng_seed=4,
            )
            cb_job = arch_cb.start_archive("/集中照片归档2", ArchiveLayout.BY_YEAR_MONTH, job_id="arch-cb-1")
            assert cb_job.status == ArchiveJobStatus.PAUSED
            assert "熔断" in cb_job.last_error
            assert cb_job.failed_items == 3
        finally:
            repo.close()


def main() -> int:
    test_dual_channel_recall()
    test_rate_limit_pause_and_resume()
    test_auth_expired_tree_resume_skips_done_dirs()
    test_failed_dir_retry_and_crash_recovery()
    test_exclude_skip_defer_and_dedup()
    test_archive_copy_fault_resume()
    perf = test_scale_150k_performance_budget()

    result = {
        "passed": True,
        "dualChannelRecallComplete": True,
        "rateLimitPauseResume": True,
        "authExpiredPauseResume": True,
        "failedDirRetry": True,
        "scale150kBudgetPassed": True,
        "performance": perf,
    }
    ev_dir = os.environ.get("BPM_EVIDENCE_DIR")
    if ev_dir:
        out = pathlib.Path(ev_dir) / "scanner-fault-results.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
