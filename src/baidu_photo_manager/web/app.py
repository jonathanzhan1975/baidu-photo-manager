"""FastAPI application composition root assembling adapters, services, and static UI."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import asdict
import pathlib
import threading
from typing import Callable

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from baidu_photo_manager import __version__
from baidu_photo_manager.adapters.baidu_cookie import BaiduCookieClient
from baidu_photo_manager.adapters.credential_store import LocalCredentialStore
from baidu_photo_manager.adapters.sqlite_repo import SqliteRepository
from baidu_photo_manager.adapters.thumbnail_cache import DiskThumbnailCache
from baidu_photo_manager.application.archiver import ArchiveService
from baidu_photo_manager.application.manager import CatalogService
from baidu_photo_manager.application.scanner import ScanService
from baidu_photo_manager.application.thumbnail_service import ThumbnailService
from baidu_photo_manager.domain.models import (
    ArchiveJob,
    ArchiveJobStatus,
    ArchiveLayout,
    DecisionStatus,
    DirRuleAction,
    ScanJob,
    ScanMode,
)
from baidu_photo_manager.domain.protocols import BaiduClientProtocol, ClockProtocol
from baidu_photo_manager.web.routes import router

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"


class AppContext:
    def __init__(
        self,
        data_dir: pathlib.Path,
        *,
        client_factory: Callable[[str, str], BaiduClientProtocol] | None = None,
        clock: ClockProtocol | None = None,
        min_interval: float = 0.5,
        max_interval: float = 1.5,
        page_size: int = 1000,
        rng_seed: int | None = None,
    ) -> None:
        self.data_dir = pathlib.Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.repo = SqliteRepository(self.data_dir / "index.db")
        self.cred_store = LocalCredentialStore(self.data_dir)
        self.thumb_cache = DiskThumbnailCache(self.data_dir / "thumb_cache")
        self.catalog = CatalogService(self.repo, clock=clock)
        self._client_factory = client_factory or (lambda b, s: BaiduCookieClient(b, s))
        self._clock = clock
        self._min_interval = min_interval
        self._max_interval = max_interval
        self._page_size = page_size
        self._rng_seed = rng_seed

        self._lock = threading.RLock()
        self._client: BaiduClientProtocol | None = None
        self._scan_service: ScanService | None = None
        self._scan_thread: threading.Thread | None = None
        self._archive_service: ArchiveService | None = None
        self._archive_thread: threading.Thread | None = None
        self._rebuild_client()

    def _rebuild_client(self) -> None:
        with self._lock:
            old = self._client
            creds = self.cred_store.load()
            if creds is None:
                self._client = None
            else:
                self._client = self._client_factory(creds[0], creds[1])
            if old is not None and hasattr(old, "close"):
                try:
                    old.close()
                except Exception:
                    pass

    def _require_client(self) -> BaiduClientProtocol:
        with self._lock:
            if self._client is None:
                self._rebuild_client()
            if self._client is None:
                raise LookupError("尚未配置百度网盘 Cookie（BDUSS 与 STOKEN）")
            return self._client

    def get_config_status(self) -> dict:
        return self.cred_store.get_masked_status()

    def save_credentials(self, bduss: str, stoken: str) -> dict:
        self.cred_store.save(bduss, stoken)
        self._rebuild_client()
        return self.cred_store.get_masked_status()

    def test_connection(self) -> dict:
        client = self._require_client()
        quota = client.get_quota()
        return {
            "connected": True,
            "total_bytes": quota.total_bytes,
            "used_bytes": quota.used_bytes,
            "free_bytes": quota.free_bytes,
            "is_vip": quota.is_vip,
        }

    def _is_scan_running_unlocked(self) -> bool:
        return self._scan_thread is not None and self._scan_thread.is_alive()

    def _launch_scan_thread(self, fn: Callable[[ScanService], ScanJob]) -> dict:
        with self._lock:
            if self._is_scan_running_unlocked():
                raise RuntimeError("已有扫描任务正在运行中")
            client = self._require_client()
            svc = ScanService(
                self.repo,
                client,
                clock=self._clock,
                min_interval=self._min_interval,
                max_interval=self._max_interval,
                page_size=self._page_size,
                rng_seed=self._rng_seed,
            )
            self._scan_service = svc

            def runner() -> None:
                try:
                    fn(svc)
                except Exception as exc:
                    latest = self.repo.get_latest_scan_job()
                    if latest is not None and latest.status.value == "running":
                        from baidu_photo_manager.domain.models import ScanJobStatus

                        self.repo.update_scan_job(
                            latest.job_id,
                            status=ScanJobStatus.FAILED,
                            last_error=str(exc),
                        )

            self._scan_thread = threading.Thread(target=runner, daemon=True, name="bpm-scanner")
            self._scan_thread.start()
            return {"started": True}

    def start_scan(
        self,
        mode: ScanMode,
        root_path: str,
        include_videos: bool,
        defer_my_resources: bool = True,
    ) -> dict:
        import uuid

        jid = f"scan-{uuid.uuid4().hex[:10]}"
        res = self._launch_scan_thread(
            lambda svc: svc.start_scan(
                mode=mode,
                root_path=root_path,
                include_videos=include_videos,
                job_id=jid,
                defer_my_resources=defer_my_resources,
            )
        )
        res["job_id"] = jid
        return res

    def start_my_resources_scan(self) -> dict:
        import uuid

        # Unlock /我的资源 root while preserving all existing child exclusions (e.g., excluded course/resource folders)
        self.catalog.set_directory_rule("/我的资源", DirRuleAction.UNSET)
        jid = f"scan-myres-{uuid.uuid4().hex[:8]}"
        res = self._launch_scan_thread(
            lambda svc: svc.start_scan(
                mode=ScanMode.TREE_DEEP,
                root_path="/我的资源",
                include_videos=True,
                job_id=jid,
                defer_my_resources=False,
            )
        )
        res["job_id"] = jid
        return res

    def pause_scan(self) -> dict:
        with self._lock:
            if self._scan_service is not None:
                self._scan_service.request_pause()
                return {"pausing": True}
            return {"pausing": False}

    def resume_scan(self, job_id: str | None) -> dict:
        target_id = job_id
        if not target_id:
            latest = self.repo.get_latest_scan_job()
            if latest is None:
                raise LookupError("没有可继续的扫描任务")
            target_id = latest.job_id
        elif self.repo.get_scan_job(target_id) is None:
            raise LookupError(f"未找到扫描任务: {target_id}")
        res = self._launch_scan_thread(lambda svc: svc.resume_job(target_id))
        res["job_id"] = target_id
        return res

    def retry_failed_dirs(self, job_id: str | None) -> dict:
        target_id = job_id
        if not target_id:
            latest = self.repo.get_latest_scan_job()
            if latest is None:
                raise LookupError("没有可重试的扫描任务")
            target_id = latest.job_id
        elif self.repo.get_scan_job(target_id) is None:
            raise LookupError(f"未找到扫描任务: {target_id}")
        res = self._launch_scan_thread(lambda svc: svc.retry_failed_dirs(target_id))
        res["job_id"] = target_id
        return res

    def get_scan_status(self) -> dict:
        with self._lock:
            running = self._is_scan_running_unlocked()
        job = self.repo.get_latest_scan_job()
        if job is None:
            return {"running": running, "job": None, "failed_dirs": []}
        failed = [
            {"dir_path": ck.target_key, "retry_count": ck.retry_count, "last_error": ck.last_error}
            for ck in self.repo.list_checkpoints(job.job_id, "tree", status="failed")
        ]
        job_dict = asdict(job)
        job_dict["mode"] = job.mode.value
        job_dict["status"] = job.status.value
        return {"running": running, "job": job_dict, "failed_dirs": failed}

    def get_overview(self) -> dict:
        return self.catalog.get_overview()

    def get_directories(
        self,
        search: str,
        limit: int,
        hide_excluded: bool = False,
        depth: int = 0,
    ) -> list[dict]:
        return self.catalog.get_directories(
            search=search,
            limit=limit,
            hide_excluded=hide_excluded,
            depth=depth,
        )

    def set_directory_rule(self, dir_path: str, action: DirRuleAction) -> dict:
        return self.catalog.set_directory_rule(dir_path, action)

    def query_media(self, **kwargs) -> dict:
        return self.catalog.query_media(**kwargs)

    def set_media_decision(self, fs_ids: list[int], status: DecisionStatus, primary_fs_id: int | None) -> dict:
        return self.catalog.set_media_decision(fs_ids, status, primary_fs_id=primary_fs_id)

    def analyze_dedup(self) -> dict:
        return self.catalog.analyze_dedup()

    def get_dedup_groups(self, page: int, page_size: int) -> dict:
        return self.catalog.get_dedup_groups(page=page, page_size=page_size)

    def apply_auto_dedup(self) -> dict:
        return self.catalog.apply_auto_dedup()

    def get_thumbnail(self, fs_id: int) -> tuple[bytes, str]:
        with self._lock:
            client = self._client
        svc = ThumbnailService(self.repo, client, self.thumb_cache)
        return svc.get_thumbnail(fs_id)

    def export_csv(self, scope: str) -> bytes:
        return self.catalog.export_csv_bytes(scope=scope)

    def export_json(self, scope: str) -> bytes:
        return self.catalog.export_json_bytes(scope=scope)

    def _is_archive_running_unlocked(self) -> bool:
        return self._archive_thread is not None and self._archive_thread.is_alive()

    def preview_archive(self, target_root: str, layout: ArchiveLayout, limit_items: int) -> dict:
        svc = ArchiveService(
            self.repo,
            self._client,  # type: ignore[arg-type]
            clock=self._clock,
            min_interval=self._min_interval,
            max_interval=self._max_interval,
            rng_seed=self._rng_seed,
        )
        return svc.preview_plan(target_root=target_root, layout=layout, limit_items=limit_items)

    def _launch_archive_thread(self, svc: ArchiveService, fn: Callable[[ArchiveService], ArchiveJob]) -> dict:
        with self._lock:
            if self._is_archive_running_unlocked():
                raise RuntimeError("已有云端归集任务正在运行中")
            self._archive_service = svc

            def runner() -> None:
                try:
                    fn(svc)
                except Exception as exc:
                    latest = self.repo.get_latest_archive_job()
                    if latest is not None and latest.status == ArchiveJobStatus.RUNNING:
                        self.repo.update_archive_job(
                            latest.job_id,
                            status=ArchiveJobStatus.FAILED,
                            last_error=str(exc),
                        )

            self._archive_thread = threading.Thread(target=runner, daemon=True, name="bpm-archiver")
            self._archive_thread.start()
            return {"started": True}

    def start_archive(self, target_root: str, layout: ArchiveLayout, limit_items: int, batch_size: int) -> dict:
        with self._lock:
            if self._is_archive_running_unlocked():
                raise RuntimeError("已有云端归集任务正在运行中")
            client = self._require_client()
            svc = ArchiveService(
                self.repo,
                client,
                clock=self._clock,
                min_interval=self._min_interval,
                max_interval=self._max_interval,
                batch_size=batch_size,
                rng_seed=self._rng_seed,
            )
            job = svc.prepare_archive(
                target_root=target_root,
                layout=layout,
                limit_items=limit_items,
                check_quota=True,
            )
            res = self._launch_archive_thread(svc, lambda s: s.run_prepared_job(job.job_id))
            res["job_id"] = job.job_id
            return res

    def pause_archive(self) -> dict:
        with self._lock:
            if self._archive_service is not None:
                self._archive_service.request_pause()
                return {"pausing": True}
            return {"pausing": False}

    def _make_archive_service_unlocked(self) -> ArchiveService:
        client = self._require_client()
        return ArchiveService(
            self.repo,
            client,
            clock=self._clock,
            min_interval=self._min_interval,
            max_interval=self._max_interval,
            rng_seed=self._rng_seed,
        )

    def resume_archive(self, job_id: str | None) -> dict:
        with self._lock:
            if self._is_archive_running_unlocked():
                raise RuntimeError("已有云端归集任务正在运行中")
            target_id = job_id
            if not target_id:
                latest = self.repo.get_latest_archive_job()
                if latest is None:
                    raise LookupError("没有可继续的云端归集任务")
                target_id = latest.job_id
            elif self.repo.get_archive_job(target_id) is None:
                raise LookupError(f"未找到云端归集任务: {target_id}")
            svc = self._make_archive_service_unlocked()
            res = self._launch_archive_thread(svc, lambda s: s.resume_archive(target_id))
            res["job_id"] = target_id
            return res

    def retry_archive_failed(self, job_id: str | None) -> dict:
        with self._lock:
            if self._is_archive_running_unlocked():
                raise RuntimeError("已有云端归集任务正在运行中")
            target_id = job_id
            if not target_id:
                latest = self.repo.get_latest_archive_job()
                if latest is None:
                    raise LookupError("没有可重试的云端归集任务")
                target_id = latest.job_id
            elif self.repo.get_archive_job(target_id) is None:
                raise LookupError(f"未找到云端归集任务: {target_id}")
            svc = self._make_archive_service_unlocked()
            res = self._launch_archive_thread(svc, lambda s: s.retry_failed(target_id))
            res["job_id"] = target_id
            return res

    def get_archive_status(self) -> dict:
        with self._lock:
            running = self._is_archive_running_unlocked()
        job = self.repo.get_latest_archive_job()
        if job is None:
            return {"running": running, "job": None, "failed_items": []}
        failed = [
            {
                "fs_id": it.fs_id,
                "src_path": it.src_path,
                "dest_dir": it.dest_dir,
                "target_name": it.target_name,
                "last_error": it.last_error,
            }
            for it in self.repo.list_failed_archive_items(job.job_id, limit=50)
        ]
        job_dict = asdict(job)
        job_dict["layout"] = job.layout.value
        job_dict["status"] = job.status.value
        return {"running": running, "job": job_dict, "failed_items": failed}

    def shutdown(self) -> None:
        with self._lock:
            if self._scan_service is not None:
                self._scan_service.request_pause()
            if self._archive_service is not None:
                self._archive_service.request_pause()
            scan_thread = self._scan_thread
            arch_thread = self._archive_thread
        if scan_thread is not None and scan_thread.is_alive():
            scan_thread.join(timeout=3.0)
        if arch_thread is not None and arch_thread.is_alive():
            arch_thread.join(timeout=3.0)
        with self._lock:
            if self._client is not None and hasattr(self._client, "close"):
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
        self.repo.close()


def create_app(
    data_dir: pathlib.Path,
    *,
    client_factory: Callable[[str, str], BaiduClientProtocol] | None = None,
    clock: ClockProtocol | None = None,
    min_interval: float = 0.5,
    max_interval: float = 1.5,
    page_size: int = 1000,
    rng_seed: int | None = None,
) -> FastAPI:
    ctx = AppContext(
        data_dir,
        client_factory=client_factory,
        clock=clock,
        min_interval=min_interval,
        max_interval=max_interval,
        page_size=page_size,
        rng_seed=rng_seed,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        ctx.shutdown()

    app = FastAPI(title="百度网盘照片与短视频集中管理台", version=__version__, lifespan=lifespan)
    app.state.ctx = ctx
    app.include_router(router)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(str(STATIC_DIR / "index.html"), media_type="text/html; charset=utf-8")

    return app
