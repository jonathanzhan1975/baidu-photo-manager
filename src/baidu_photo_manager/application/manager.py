"""Catalog management, directory rules, dedup workflow, and UTF-8 export service."""
from __future__ import annotations

import csv
import io
import json
import time

from baidu_photo_manager.domain.models import DecisionStatus, DirRuleAction
from baidu_photo_manager.domain.protocols import ClockProtocol, RepositoryProtocol


class _SysClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class CatalogService:
    def __init__(self, repo: RepositoryProtocol, clock: ClockProtocol | None = None) -> None:
        self._repo = repo
        self._clock: ClockProtocol = clock or _SysClock()

    def get_overview(self) -> dict:
        return self._repo.get_overview()

    def get_directories(
        self,
        search: str = "",
        limit: int = 200,
        hide_excluded: bool = False,
        depth: int = 0,
    ) -> list[dict]:
        return self._repo.get_directory_heatmap(
            search=search,
            limit=limit,
            hide_excluded=hide_excluded,
            depth=depth,
        )

    def set_directory_rule(self, dir_path: str, action: DirRuleAction) -> dict:
        self._repo.set_dir_rule(dir_path, action, self._clock.now())
        return {"dir_path": dir_path, "action": action.value, "overview": self._repo.get_overview()}

    def query_media(
        self,
        *,
        media_kind: str = "",
        source_tag: str = "",
        dir_prefix: str = "",
        inferred_ym: str = "",
        min_size: int = 0,
        decision: str = "",
        search: str = "",
        only_effective: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        return self._repo.query_media(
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

    def set_media_decision(
        self,
        fs_ids: list[int],
        status: DecisionStatus,
        primary_fs_id: int | None = None,
    ) -> dict:
        updated = self._repo.set_media_decisions(fs_ids, status, self._clock.now(), primary_fs_id=primary_fs_id)
        return {"updated": updated, "status": status.value}

    def analyze_dedup(self) -> dict:
        return self._repo.get_dedup_summary()

    def get_dedup_groups(self, page: int = 1, page_size: int = 50) -> dict:
        return self._repo.get_dedup_groups(page=page, page_size=page_size)

    def apply_auto_dedup(self) -> dict:
        res = self._repo.apply_auto_dedup_decisions(self._clock.now())
        res["overview"] = self._repo.get_overview()
        return res

    def export_csv_bytes(self, scope: str = "keep") -> bytes:
        rows = self._repo.iter_export_rows(scope=scope)
        buf = io.StringIO()
        fieldnames = [
            "fs_id",
            "path",
            "parent_dir",
            "filename",
            "ext",
            "size",
            "md5",
            "media_kind",
            "source_tag",
            "inferred_ym",
            "local_mtime",
            "server_mtime",
            "paired_photo_fs_id",
            "dir_action",
            "decision_status",
            "primary_fs_id",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})
        # UTF-8 with BOM so Windows Excel renders Chinese paths cleanly
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def export_json_bytes(self, scope: str = "keep") -> bytes:
        rows = self._repo.iter_export_rows(scope=scope)
        payload = {
            "scope": scope,
            "total": len(rows),
            "overview": self._repo.get_overview(),
            "items": rows,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
