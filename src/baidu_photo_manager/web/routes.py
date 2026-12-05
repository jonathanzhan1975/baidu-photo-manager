"""FastAPI REST routes (strictly decoupled from adapters)."""
from __future__ import annotations

from dataclasses import asdict
from typing import Protocol

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from baidu_photo_manager.domain.models import (
    ArchiveLayout,
    AuthExpiredError,
    BaiduApiError,
    DecisionStatus,
    DirRuleAction,
    ScanMode,
)

router = APIRouter(prefix="/api")


class AppContextProtocol(Protocol):
    def get_config_status(self) -> dict: ...
    def save_credentials(self, bduss: str, stoken: str) -> dict: ...
    def test_connection(self) -> dict: ...
    def start_scan(
        self,
        mode: ScanMode,
        root_path: str,
        include_videos: bool,
        defer_my_resources: bool = True,
    ) -> dict: ...
    def start_my_resources_scan(self) -> dict: ...
    def pause_scan(self) -> dict: ...
    def resume_scan(self, job_id: str | None) -> dict: ...
    def retry_failed_dirs(self, job_id: str | None) -> dict: ...
    def get_scan_status(self) -> dict: ...
    def get_overview(self) -> dict: ...
    def get_directories(self, search: str, limit: int, hide_excluded: bool = False, depth: int = 0) -> list[dict]: ...
    def set_directory_rule(self, dir_path: str, action: DirRuleAction) -> dict: ...
    def query_media(self, **kwargs) -> dict: ...
    def set_media_decision(self, fs_ids: list[int], status: DecisionStatus, primary_fs_id: int | None) -> dict: ...
    def analyze_dedup(self) -> dict: ...
    def get_dedup_groups(self, page: int, page_size: int) -> dict: ...
    def apply_auto_dedup(self) -> dict: ...
    def get_thumbnail(self, fs_id: int) -> tuple[bytes, str]: ...
    def export_csv(self, scope: str) -> bytes: ...
    def export_json(self, scope: str) -> bytes: ...
    def preview_archive(self, target_root: str, layout: ArchiveLayout, limit_items: int) -> dict: ...
    def start_archive(self, target_root: str, layout: ArchiveLayout, limit_items: int, batch_size: int) -> dict: ...
    def pause_archive(self) -> dict: ...
    def resume_archive(self, job_id: str | None) -> dict: ...
    def retry_archive_failed(self, job_id: str | None) -> dict: ...
    def get_archive_status(self) -> dict: ...


def _ctx(request: Request) -> AppContextProtocol:
    return request.app.state.ctx


class CredentialsIn(BaseModel):
    bduss: str = Field(min_length=1)
    stoken: str = Field(min_length=1)


class ScanStartIn(BaseModel):
    mode: ScanMode = ScanMode.DUAL
    root_path: str = "/"
    include_videos: bool = True
    defer_my_resources: bool = True


class ScanJobActionIn(BaseModel):
    job_id: str | None = None


class DirRuleIn(BaseModel):
    dir_path: str = Field(min_length=1)
    action: DirRuleAction


class MediaDecisionIn(BaseModel):
    fs_ids: list[int] = Field(min_length=1)
    status: DecisionStatus
    primary_fs_id: int | None = None


class ArchivePreviewIn(BaseModel):
    target_root: str = "/集中照片归档"
    layout: ArchiveLayout = ArchiveLayout.BY_YEAR_MONTH
    limit_items: int = Field(default=0, ge=0)


class ArchiveStartIn(BaseModel):
    target_root: str = "/集中照片归档"
    layout: ArchiveLayout = ArchiveLayout.BY_YEAR_MONTH
    limit_items: int = Field(default=0, ge=0)
    batch_size: int = Field(default=50, ge=1, le=200)


class ArchiveJobActionIn(BaseModel):
    job_id: str | None = None


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.get("/config/status")
def config_status(request: Request) -> dict:
    return _ctx(request).get_config_status()


@router.post("/config/credentials")
def save_credentials(payload: CredentialsIn, request: Request) -> dict:
    try:
        return _ctx(request).save_credentials(payload.bduss, payload.stoken)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/config/test")
def test_connection(request: Request) -> dict:
    try:
        return _ctx(request).test_connection()
    except LookupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AuthExpiredError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except BaiduApiError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/scan/start")
def scan_start(payload: ScanStartIn, request: Request) -> dict:
    try:
        return _ctx(request).start_scan(
            payload.mode,
            payload.root_path,
            payload.include_videos,
            payload.defer_my_resources,
        )
    except LookupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/scan/my-resources")
def scan_my_resources(request: Request) -> dict:
    try:
        return _ctx(request).start_my_resources_scan()
    except LookupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/scan/pause")
def scan_pause(request: Request) -> dict:
    return _ctx(request).pause_scan()


@router.post("/scan/resume")
def scan_resume(request: Request, payload: ScanJobActionIn | None = None) -> dict:
    try:
        return _ctx(request).resume_scan(payload.job_id if payload else None)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/scan/retry-failed")
def scan_retry_failed(request: Request, payload: ScanJobActionIn | None = None) -> dict:
    try:
        return _ctx(request).retry_failed_dirs(payload.job_id if payload else None)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/scan/status")
def scan_status(request: Request) -> dict:
    return _ctx(request).get_scan_status()


@router.get("/overview")
def overview(request: Request) -> dict:
    return _ctx(request).get_overview()


@router.get("/directories")
def list_directories(
    request: Request,
    search: str = "",
    limit: int = Query(default=200, ge=1, le=1000),
    hide_excluded: bool = False,
    depth: int = Query(default=0, ge=0, le=5),
) -> dict:
    items = _ctx(request).get_directories(
        search=search,
        limit=limit,
        hide_excluded=hide_excluded,
        depth=depth,
    )
    return {"items": items}


@router.post("/directories/rule")
def set_directory_rule(payload: DirRuleIn, request: Request) -> dict:
    return _ctx(request).set_directory_rule(payload.dir_path, payload.action)


@router.get("/media")
def list_media(
    request: Request,
    media_kind: str = "",
    source_tag: str = "",
    dir_prefix: str = "",
    inferred_ym: str = "",
    min_size: int = Query(default=0, ge=0),
    decision: str = "",
    search: str = "",
    only_effective: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> dict:
    return _ctx(request).query_media(
        media_kind=media_kind,
        source_tag=source_tag,
        dir_prefix=dir_prefix,
        inferred_ym=inferred_ym,
        min_size=min_size,
        decision=decision,
        search=search,
        only_effective=only_effective,
        page=page,
        page_size=page_size,
    )


@router.post("/media/decision")
def set_media_decision(payload: MediaDecisionIn, request: Request) -> dict:
    return _ctx(request).set_media_decision(payload.fs_ids, payload.status, payload.primary_fs_id)


@router.post("/dedup/analyze")
def dedup_analyze(request: Request) -> dict:
    return _ctx(request).analyze_dedup()


@router.get("/dedup/groups")
def dedup_groups(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
) -> dict:
    return _ctx(request).get_dedup_groups(page=page, page_size=page_size)


@router.post("/dedup/apply-auto")
def dedup_apply_auto(request: Request) -> dict:
    return _ctx(request).apply_auto_dedup()


@router.get("/thumbnail/{fs_id}")
def thumbnail_proxy(fs_id: int, request: Request) -> Response:
    try:
        data, media_type = _ctx(request).get_thumbnail(fs_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AuthExpiredError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Thumbnail fetch failed") from exc
    return Response(content=data, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"})


@router.get("/export")
def export_catalog(
    request: Request,
    format: str = Query(default="csv", pattern="^(csv|json)$"),
    scope: str = Query(default="keep", pattern="^(keep|all)$"),
) -> Response:
    if format == "json":
        content = _ctx(request).export_json(scope=scope)
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="baidu_photos_{scope}.json"'},
        )
    content = _ctx(request).export_csv(scope=scope)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="baidu_photos_{scope}.csv"'},
    )


@router.post("/archive/preview")
def archive_preview(payload: ArchivePreviewIn, request: Request) -> dict:
    try:
        return _ctx(request).preview_archive(payload.target_root, payload.layout, payload.limit_items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/archive/start")
def archive_start(payload: ArchiveStartIn, request: Request) -> dict:
    try:
        return _ctx(request).start_archive(
            payload.target_root,
            payload.layout,
            payload.limit_items,
            payload.batch_size,
        )
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/archive/pause")
def archive_pause(request: Request) -> dict:
    return _ctx(request).pause_archive()


@router.post("/archive/resume")
def archive_resume(request: Request, payload: ArchiveJobActionIn | None = None) -> dict:
    try:
        return _ctx(request).resume_archive(payload.job_id if payload else None)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/archive/retry-failed")
def archive_retry_failed(request: Request, payload: ArchiveJobActionIn | None = None) -> dict:
    try:
        return _ctx(request).retry_archive_failed(payload.job_id if payload else None)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/archive/status")
def archive_status(request: Request) -> dict:
    return _ctx(request).get_archive_status()
