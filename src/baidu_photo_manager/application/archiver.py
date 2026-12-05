"""Phase 3 (Scheme A) non-destructive cloud copy archive service with checkpoint resume."""
from __future__ import annotations

import posixpath
import threading
import time
import uuid

from baidu_photo_manager.domain.archive import build_archive_plan, validate_target_root
from baidu_photo_manager.domain.models import (
    ArchiveJob,
    ArchiveJobStatus,
    ArchiveLayout,
    AuthExpiredError,
    BaiduApiError,
    RateLimitedError,
)
from baidu_photo_manager.domain.parser import normalize_posix_path
from baidu_photo_manager.domain.protocols import BaiduClientProtocol, ClockProtocol, RepositoryProtocol
from baidu_photo_manager.domain.rate_limit import RateLimiter


class _RealClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class ArchiveService:
    def __init__(
        self,
        repo: RepositoryProtocol,
        client: BaiduClientProtocol,
        *,
        clock: ClockProtocol | None = None,
        min_interval: float = 0.5,
        max_interval: float = 1.2,
        max_rate_limit_retries: int = 3,
        max_consecutive_failed_batches: int = 3,
        batch_size: int = 50,
        rng_seed: int | None = None,
    ) -> None:
        self._repo = repo
        self._client = client
        self._clock: ClockProtocol = clock or _RealClock()
        self._limiter = RateLimiter(
            self._clock,
            min_interval=min_interval,
            max_interval=max_interval,
            seed=rng_seed,
        )
        self._max_rl_retries = max_rate_limit_retries
        self._max_consecutive_failed_batches = max(1, int(max_consecutive_failed_batches))
        self._batch_size = max(1, min(200, int(batch_size)))
        self._pause_event = threading.Event()

    def request_pause(self) -> None:
        self._pause_event.set()

    def preview_plan(
        self,
        target_root: str = "/集中照片归档",
        layout: ArchiveLayout = ArchiveLayout.BY_YEAR_MONTH,
        limit_items: int = 0,
    ) -> dict:
        """Pure read-only dry-run plan preview (never writes to Baidu Netdisk)."""
        rows = self._repo.iter_export_rows(scope="keep")
        plan = build_archive_plan(rows, target_root=target_root, layout=layout, limit_items=limit_items)
        samples = [
            {
                "fs_id": it.fs_id,
                "src_path": it.src_path,
                "dest_dir": it.dest_dir,
                "target_name": it.target_name,
                "dest_path": f"{it.dest_dir}/{it.target_name}",
                "size": it.size,
            }
            for it in plan["items"][:30]
        ]
        return {
            "target_root": plan["target_root"],
            "layout": plan["layout"],
            "total_items": plan["total_items"],
            "total_bytes": plan["total_bytes"],
            "required_dirs_count": len(plan["required_dirs"]),
            "renamed_collisions": plan["renamed_collisions"],
            "sample_items": samples,
        }

    def prepare_archive(
        self,
        target_root: str = "/集中照片归档",
        layout: ArchiveLayout = ArchiveLayout.BY_YEAR_MONTH,
        limit_items: int = 0,
        check_quota: bool = True,
        job_id: str | None = None,
    ) -> ArchiveJob:
        self._pause_event.clear()
        norm_root = validate_target_root(target_root)
        jid = job_id or f"arch-{uuid.uuid4().hex[:10]}"
        rows = self._repo.iter_export_rows(scope="keep")
        plan = build_archive_plan(rows, target_root=norm_root, layout=layout, limit_items=limit_items, job_id=jid)
        if plan["total_items"] <= 0:
            raise ValueError("当前待保留清单为空，没有需要归集的文件")

        if check_quota:
            quota = self._client.get_quota()
            required_with_margin = int(plan["total_bytes"] * 1.05)
            if quota.free_bytes < required_with_margin:
                need_gb = required_with_margin / (1024**3)
                free_gb = quota.free_bytes / (1024**3)
                raise ValueError(
                    f"网盘剩余空间不足：归集需要约 {need_gb:.2f} GB（含5%余量），当前仅剩 {free_gb:.2f} GB"
                )

        job = self._repo.create_archive_job_with_items(
            jid,
            norm_root,
            layout,
            plan["total_items"],
            plan["total_bytes"],
            plan["renamed_collisions"],
            self._clock.now(),
            plan["items"],
        )
        return job

    def run_prepared_job(self, job_id: str) -> ArchiveJob:
        return self._execute_job(job_id)

    def start_archive(
        self,
        target_root: str = "/集中照片归档",
        layout: ArchiveLayout = ArchiveLayout.BY_YEAR_MONTH,
        limit_items: int = 0,
        check_quota: bool = True,
        job_id: str | None = None,
    ) -> ArchiveJob:
        job = self.prepare_archive(
            target_root=target_root,
            layout=layout,
            limit_items=limit_items,
            check_quota=check_quota,
            job_id=job_id,
        )
        return self._execute_job(job.job_id)

    def resume_archive(self, job_id: str) -> ArchiveJob:
        job = self._repo.get_archive_job(job_id)
        if job is None:
            raise LookupError(f"Unknown archive job: {job_id}")
        self._pause_event.clear()
        self._repo.update_archive_job(job_id, status=ArchiveJobStatus.RUNNING, last_error="", updated_at=self._clock.now())
        return self._execute_job(job_id)

    def retry_failed(self, job_id: str) -> ArchiveJob:
        job = self._repo.get_archive_job(job_id)
        if job is None:
            raise LookupError(f"Unknown archive job: {job_id}")
        self._repo.reset_failed_archive_items(job_id)
        return self.resume_archive(job_id)

    def _call_with_rate_limit(self, fn):
        attempt = 0
        while True:
            self._limiter.wait_slot()
            try:
                res = fn()
                self._limiter.record_success()
                return res
            except RateLimitedError:
                if attempt >= self._max_rl_retries:
                    raise
                attempt += 1
                self._limiter.backoff_for_rate_limit()

    def _ensure_dirs_for_batch(self, target_root: str, dest_dirs: set[str], created_dirs: set[str]) -> None:
        needed: set[str] = set()
        for d in dest_dirs:
            cur = normalize_posix_path(d)
            while cur and cur != "/":
                needed.add(cur)
                if cur == target_root:
                    break
                cur = posixpath.dirname(cur) or "/"

        ordered = sorted((p for p in needed if p not in created_dirs), key=lambda p: (p.count("/"), p))
        for dir_path in ordered:
            self._call_with_rate_limit(lambda p=dir_path: self._client.create_dir(p))
            created_dirs.add(dir_path)

    def _execute_job(self, job_id: str) -> ArchiveJob:
        job = self._repo.get_archive_job(job_id)
        assert job is not None
        created_dirs: set[str] = set()
        consecutive_failed_batches = 0

        try:
            while True:
                if self._pause_event.is_set():
                    self._repo.update_archive_job(
                        job_id,
                        status=ArchiveJobStatus.PAUSED,
                        last_error="用户手动暂停云端归集",
                        updated_at=self._clock.now(),
                    )
                    return self._repo.refresh_archive_counters(job_id, self._clock.now())

                batch = self._repo.claim_pending_archive_items(job_id, limit=self._batch_size)
                if not batch:
                    break

                self._ensure_dirs_for_batch(job.target_root, {it.dest_dir for it in batch}, created_dirs)

                specs = [
                    {"src_path": it.src_path, "dest_dir": it.dest_dir, "target_name": it.target_name}
                    for it in batch
                ]
                try:
                    results = self._call_with_rate_limit(lambda s=specs: self._client.copy_files(s))
                except (AuthExpiredError, RateLimitedError):
                    raise
                except BaiduApiError as exc:
                    updates = [(it.fs_id, "failed", str(exc)) for it in batch]
                    self._repo.update_archive_items_status(job_id, updates)
                    consecutive_failed_batches += 1
                    if consecutive_failed_batches >= self._max_consecutive_failed_batches:
                        self._repo.update_archive_job(
                            job_id,
                            status=ArchiveJobStatus.PAUSED,
                            last_error=f"连续 {consecutive_failed_batches} 个批次全部失败，已自动熔断暂停: {exc}",
                            updated_at=self._clock.now(),
                        )
                        return self._repo.refresh_archive_counters(job_id, self._clock.now())
                    self._repo.refresh_archive_counters(job_id, self._clock.now())
                    continue

                by_src = {normalize_posix_path(r.src_path): r for r in results}
                updates: list[tuple[int, str, str]] = []
                for it in batch:
                    res = by_src.get(normalize_posix_path(it.src_path))
                    if res is None:
                        updates.append((it.fs_id, "failed", "missing result from copy_files"))
                    else:
                        updates.append((it.fs_id, res.status, res.message))
                self._repo.update_archive_items_status(job_id, updates)

                ok_count = sum(1 for _, st, _ in updates if st in {"done", "skipped_existing"})
                if updates and ok_count == 0:
                    consecutive_failed_batches += 1
                    sample_err = next((msg for _, st, msg in updates if st == "failed" and msg), "batch failed")
                    if consecutive_failed_batches >= self._max_consecutive_failed_batches:
                        self._repo.update_archive_job(
                            job_id,
                            status=ArchiveJobStatus.PAUSED,
                            last_error=f"连续 {consecutive_failed_batches} 个批次全部失败，已自动熔断暂停: {sample_err}",
                            updated_at=self._clock.now(),
                        )
                        return self._repo.refresh_archive_counters(job_id, self._clock.now())
                else:
                    consecutive_failed_batches = 0

                self._repo.refresh_archive_counters(job_id, self._clock.now())

            item_count = self._repo.count_archive_items(job_id)
            if job.total_items > 0 and item_count != job.total_items:
                self._repo.update_archive_job(
                    job_id,
                    status=ArchiveJobStatus.FAILED,
                    last_error=f"归集明细不完整（计划 {job.total_items}，实际 {item_count}），请重建归集任务",
                    updated_at=self._clock.now(),
                )
                return self._repo.refresh_archive_counters(job_id, self._clock.now())

            refreshed = self._repo.refresh_archive_counters(job_id, self._clock.now())
            if refreshed.failed_items > 0:
                self._repo.update_archive_job(
                    job_id,
                    status=ArchiveJobStatus.COMPLETED_WITH_ERRORS,
                    last_error=f"归集已结束，但有 {refreshed.failed_items} 个文件复制失败，请点击「重试失败项」补齐",
                    updated_at=self._clock.now(),
                )
            else:
                self._repo.update_archive_job(
                    job_id,
                    status=ArchiveJobStatus.COMPLETED,
                    last_error="",
                    updated_at=self._clock.now(),
                )
            return self._repo.refresh_archive_counters(job_id, self._clock.now())

        except AuthExpiredError as exc:
            self._repo.update_archive_job(
                job_id,
                status=ArchiveJobStatus.PAUSED,
                last_error=f"授权已过期，请更新 Cookie 后继续断点归集: {exc}",
                updated_at=self._clock.now(),
            )
            return self._repo.refresh_archive_counters(job_id, self._clock.now())
        except RateLimitedError as exc:
            self._repo.update_archive_job(
                job_id,
                status=ArchiveJobStatus.PAUSED,
                last_error=f"触发百度接口频控，已保存断点并暂停: {exc}",
                updated_at=self._clock.now(),
            )
            return self._repo.refresh_archive_counters(job_id, self._clock.now())
