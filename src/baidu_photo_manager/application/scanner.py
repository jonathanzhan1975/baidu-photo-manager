"""Dual-channel rate-limited Baidu Netdisk scanner with SQLite checkpoint resume."""
from __future__ import annotations

import threading
import time
import uuid

from baidu_photo_manager.domain.classifier import classify_file, find_live_photo_pairs
from baidu_photo_manager.domain.dedup import resolve_dir_action
from baidu_photo_manager.domain.models import (
    DEFAULT_DEFERRED_DIRS,
    AuthExpiredError,
    BaiduApiError,
    DirRuleAction,
    RateLimitedError,
    ScanCheckpoint,
    ScanJob,
    ScanJobStatus,
    ScanMode,
)
from baidu_photo_manager.domain.parser import normalize_posix_path
from baidu_photo_manager.domain.protocols import BaiduClientProtocol, ClockProtocol, RepositoryProtocol
from baidu_photo_manager.domain.rate_limit import RateLimiter


class RealClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


def _is_deferred_path(path: str) -> bool:
    return any(path == d or path.startswith(d + "/") for d in DEFAULT_DEFERRED_DIRS)


def _is_path_skipped(path: str, rules: dict[str, DirRuleAction], defer_my_resources: bool) -> bool:
    if defer_my_resources and _is_deferred_path(path):
        return True
    return resolve_dir_action(path, rules) == DirRuleAction.EXCLUDE


class ScanService:
    def __init__(
        self,
        repo: RepositoryProtocol,
        client: BaiduClientProtocol,
        *,
        clock: ClockProtocol | None = None,
        min_interval: float = 0.5,
        max_interval: float = 1.5,
        max_rate_limit_retries: int = 3,
        page_size: int = 1000,
        rng_seed: int | None = None,
    ) -> None:
        self._repo = repo
        self._client = client
        self._clock: ClockProtocol = clock or RealClock()
        self._limiter = RateLimiter(
            self._clock,
            min_interval=min_interval,
            max_interval=max_interval,
            seed=rng_seed,
        )
        self._max_rl_retries = max_rate_limit_retries
        self._page_size = page_size
        self._pause_event = threading.Event()

    def request_pause(self) -> None:
        self._pause_event.set()

    def start_scan(
        self,
        mode: ScanMode = ScanMode.DUAL,
        root_path: str = "/",
        include_videos: bool = True,
        job_id: str | None = None,
        defer_my_resources: bool = True,
    ) -> ScanJob:
        self._pause_event.clear()
        jid = job_id or f"scan-{uuid.uuid4().hex[:10]}"
        norm_root = normalize_posix_path(root_path)
        self._repo.create_scan_job(
            jid,
            mode,
            norm_root,
            include_videos,
            self._clock.now(),
            defer_my_resources=defer_my_resources,
        )
        self._init_checkpoints(jid, mode, norm_root, include_videos)
        return self._execute_job(jid)

    def resume_job(self, job_id: str) -> ScanJob:
        job = self._repo.get_scan_job(job_id)
        if job is None:
            raise LookupError(f"Unknown scan job: {job_id}")
        self._pause_event.clear()
        self._repo.update_scan_job(job_id, status=ScanJobStatus.RUNNING, last_error="", updated_at=self._clock.now())
        return self._execute_job(job_id)

    def retry_failed_dirs(self, job_id: str) -> ScanJob:
        job = self._repo.get_scan_job(job_id)
        if job is None:
            raise LookupError(f"Unknown scan job: {job_id}")
        self._repo.reset_failed_tree_dirs(job_id)
        return self.resume_job(job_id)

    def _init_checkpoints(self, job_id: str, mode: ScanMode, root_path: str, include_videos: bool) -> None:
        if mode in {ScanMode.CATEGORY_FAST, ScanMode.DUAL}:
            self._repo.upsert_checkpoint(
                ScanCheckpoint(job_id=job_id, channel="category:3", target_key="cursor", cursor=0, status="pending")
            )
            if include_videos:
                self._repo.upsert_checkpoint(
                    ScanCheckpoint(job_id=job_id, channel="category:1", target_key="cursor", cursor=0, status="pending")
                )
        if mode in {ScanMode.TREE_DEEP, ScanMode.DUAL}:
            self._repo.upsert_checkpoint(
                ScanCheckpoint(job_id=job_id, channel="tree", target_key=root_path, cursor=0, status="pending")
            )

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

    def _execute_job(self, job_id: str) -> ScanJob:
        job = self._repo.get_scan_job(job_id)
        assert job is not None

        try:
            if job.mode in {ScanMode.CATEGORY_FAST, ScanMode.DUAL}:
                channels = ["category:3"] + (["category:1"] if job.include_videos else [])
                for ch in channels:
                    cat = int(ch.split(":")[1])
                    paused = self._run_category_channel(job_id, ch, cat, job.defer_my_resources)
                    if paused:
                        return self._repo.refresh_job_counters(job_id, self._clock.now())

            if job.mode in {ScanMode.TREE_DEEP, ScanMode.DUAL}:
                paused = self._run_tree_channel(job_id, job.include_videos, job.defer_my_resources)
                if paused:
                    return self._repo.refresh_job_counters(job_id, self._clock.now())

            # Finalize Live Photo pairs once scan completes
            candidates = self._repo.list_mov_and_photo_candidates()
            pairs = find_live_photo_pairs(candidates)
            if pairs:
                self._repo.apply_live_photo_pairs(pairs)

            self._repo.update_scan_job(job_id, status=ScanJobStatus.COMPLETED, last_error="", updated_at=self._clock.now())
            return self._repo.refresh_job_counters(job_id, self._clock.now())

        except AuthExpiredError as exc:
            self._repo.update_scan_job(
                job_id,
                status=ScanJobStatus.PAUSED,
                last_error=f"授权已过期，请更新 Cookie 后继续断点扫描: {exc}",
                updated_at=self._clock.now(),
            )
            return self._repo.refresh_job_counters(job_id, self._clock.now())
        except RateLimitedError as exc:
            self._repo.update_scan_job(
                job_id,
                status=ScanJobStatus.PAUSED,
                last_error=f"触发百度接口频控，已保存断点并暂停: {exc}",
                updated_at=self._clock.now(),
            )
            return self._repo.refresh_job_counters(job_id, self._clock.now())

    def _run_category_channel(
        self,
        job_id: str,
        channel: str,
        category: int,
        defer_my_resources: bool = True,
    ) -> bool:
        ckpt = self._repo.get_checkpoint(job_id, channel, "cursor")
        if ckpt is None:
            ckpt = ScanCheckpoint(job_id=job_id, channel=channel, target_key="cursor", cursor=0, status="pending")
            self._repo.upsert_checkpoint(ckpt)
        if ckpt.status == "done":
            return False

        while True:
            if self._pause_event.is_set():
                self._repo.update_scan_job(
                    job_id, status=ScanJobStatus.PAUSED, last_error="用户手动暂停扫描", updated_at=self._clock.now()
                )
                return True

            items, has_more = self._call_with_rate_limit(
                lambda s=ckpt.cursor: self._client.list_category(category=category, start=s, num=self._page_size)
            )
            rules = self._repo.get_all_dir_rules()
            classified = [
                classify_file(f)
                for f in items
                if not _is_path_skipped(f.parent_dir, rules, defer_my_resources)
            ]
            if classified:
                self._repo.upsert_files_batch(classified)

            next_cursor = ckpt.cursor + len(items)
            ckpt.cursor = next_cursor
            ckpt.status = "done" if (not has_more or not items) else "pending"
            self._repo.upsert_checkpoint(ckpt)
            self._repo.refresh_job_counters(job_id, self._clock.now())

            if ckpt.status == "done":
                return False

    def _run_tree_channel(
        self,
        job_id: str,
        include_videos: bool,
        defer_my_resources: bool = True,
    ) -> bool:
        while True:
            if self._pause_event.is_set():
                self._repo.update_scan_job(
                    job_id, status=ScanJobStatus.PAUSED, last_error="用户手动暂停扫描", updated_at=self._clock.now()
                )
                return True

            ckpt = self._repo.claim_next_pending_tree_dir(job_id)
            if ckpt is None:
                return False

            rules = self._repo.get_all_dir_rules()
            if _is_path_skipped(ckpt.target_key, rules, defer_my_resources):
                ckpt.status = "done"
                ckpt.last_error = "skipped_excluded"
                self._repo.upsert_checkpoint(ckpt)
                self._repo.refresh_job_counters(job_id, self._clock.now())
                continue

            while True:
                if self._pause_event.is_set():
                    self._repo.update_scan_job(
                        job_id, status=ScanJobStatus.PAUSED, last_error="用户手动暂停扫描", updated_at=self._clock.now()
                    )
                    return True
                try:
                    items, has_more = self._call_with_rate_limit(
                        lambda p=ckpt.target_key, s=ckpt.cursor: self._client.list_dir(
                            dir_path=p, start=s, num=self._page_size
                        )
                    )
                except (AuthExpiredError, RateLimitedError):
                    raise
                except BaiduApiError as exc:
                    ckpt.status = "failed"
                    ckpt.retry_count += 1
                    ckpt.last_error = str(exc)
                    self._repo.upsert_checkpoint(ckpt)
                    self._repo.refresh_job_counters(job_id, self._clock.now())
                    break

                rules = self._repo.get_all_dir_rules()
                to_upsert = []
                for item in items:
                    if item.is_dir:
                        to_upsert.append(classify_file(item))
                        if _is_path_skipped(item.path, rules, defer_my_resources):
                            continue
                        existing = self._repo.get_checkpoint(job_id, "tree", item.path)
                        if existing is None:
                            self._repo.upsert_checkpoint(
                                ScanCheckpoint(
                                    job_id=job_id,
                                    channel="tree",
                                    target_key=item.path,
                                    cursor=0,
                                    status="pending",
                                )
                            )
                    else:
                        cf = classify_file(item)
                        if not include_videos and cf.media_kind.value == "video":
                            continue
                        to_upsert.append(cf)

                if to_upsert:
                    self._repo.upsert_files_batch(to_upsert)

                ckpt.cursor += len(items)
                ckpt.status = "done" if (not has_more or not items) else "pending"
                self._repo.upsert_checkpoint(ckpt)
                self._repo.refresh_job_counters(job_id, self._clock.now())

                if ckpt.status == "done":
                    break
