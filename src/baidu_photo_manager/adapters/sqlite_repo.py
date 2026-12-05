"""SQLite WAL repository for 150k+ Baidu Netdisk file metadata, checkpoints, rules, and decisions."""
from __future__ import annotations

import pathlib
import sqlite3
import threading
import time

from baidu_photo_manager.domain.dedup import choose_primary_fs_id, resolve_dir_action
from baidu_photo_manager.domain.models import (
    DEFAULT_DEFERRED_DIRS,
    ArchiveItem,
    ArchiveJob,
    ArchiveJobStatus,
    ArchiveLayout,
    CloudFile,
    DecisionStatus,
    DirRuleAction,
    MediaKind,
    PhotoSourceTag,
    ScanCheckpoint,
    ScanJob,
    ScanJobStatus,
    ScanMode,
)
from baidu_photo_manager.domain.parser import normalize_posix_path

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cloud_files (
    fs_id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    parent_dir TEXT NOT NULL,
    filename TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    md5 TEXT NOT NULL,
    category INTEGER NOT NULL,
    is_dir INTEGER NOT NULL,
    local_mtime INTEGER NOT NULL,
    server_mtime INTEGER NOT NULL,
    scan_source TEXT NOT NULL,
    media_kind TEXT NOT NULL,
    source_tag TEXT NOT NULL,
    inferred_ym TEXT NOT NULL,
    thumb_url TEXT NOT NULL,
    paired_photo_fs_id INTEGER,
    dir_action TEXT NOT NULL DEFAULT 'unset'
);

CREATE INDEX IF NOT EXISTS idx_files_dir_agg
    ON cloud_files(is_dir, parent_dir, media_kind, size, source_tag, dir_action);

CREATE INDEX IF NOT EXISTS idx_files_dedup_v3
    ON cloud_files(is_dir, md5, size, dir_action, media_kind, fs_id);

CREATE INDEX IF NOT EXISTS idx_files_filter
    ON cloud_files(is_dir, media_kind, server_mtime DESC, fs_id, size, filename);

CREATE INDEX IF NOT EXISTS idx_files_ym
    ON cloud_files(is_dir, media_kind, inferred_ym);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_jobs (
    job_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    root_path TEXT NOT NULL,
    status TEXT NOT NULL,
    include_videos INTEGER NOT NULL,
    defer_my_resources INTEGER NOT NULL DEFAULT 1,
    total_discovered INTEGER NOT NULL DEFAULT 0,
    photos_count INTEGER NOT NULL DEFAULT 0,
    videos_count INTEGER NOT NULL DEFAULT 0,
    archives_count INTEGER NOT NULL DEFAULT 0,
    dirs_scanned INTEGER NOT NULL DEFAULT 0,
    dirs_failed INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS scan_checkpoints (
    job_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    target_key TEXT NOT NULL,
    cursor INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (job_id, channel, target_key)
);

CREATE INDEX IF NOT EXISTS idx_ckpt_pending
    ON scan_checkpoints(job_id, channel, status);

CREATE TABLE IF NOT EXISTS dir_rules (
    dir_path TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS photo_decisions (
    fs_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    primary_fs_id INTEGER,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS archive_jobs (
    job_id TEXT PRIMARY KEY,
    target_root TEXT NOT NULL,
    layout TEXT NOT NULL,
    status TEXT NOT NULL,
    total_items INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    done_items INTEGER NOT NULL DEFAULT 0,
    skipped_existing_items INTEGER NOT NULL DEFAULT 0,
    failed_items INTEGER NOT NULL DEFAULT 0,
    renamed_collisions INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS archive_items (
    job_id TEXT NOT NULL,
    fs_id INTEGER NOT NULL,
    src_path TEXT NOT NULL,
    dest_dir TEXT NOT NULL,
    target_name TEXT NOT NULL,
    size INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    retries INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (job_id, fs_id)
);

CREATE INDEX IF NOT EXISTS idx_archive_items_status
    ON archive_items(job_id, status);
"""


def _row_to_cloud_file(row: sqlite3.Row) -> CloudFile:
    return CloudFile(
        fs_id=int(row["fs_id"]),
        path=row["path"],
        parent_dir=row["parent_dir"],
        filename=row["filename"],
        ext=row["ext"],
        size=int(row["size"]),
        md5=row["md5"],
        category=int(row["category"]),
        is_dir=bool(row["is_dir"]),
        local_mtime=int(row["local_mtime"]),
        server_mtime=int(row["server_mtime"]),
        scan_source=row["scan_source"],
        media_kind=MediaKind(row["media_kind"]),
        source_tag=PhotoSourceTag(row["source_tag"]),
        inferred_ym=row["inferred_ym"],
        thumb_url=row["thumb_url"],
        paired_photo_fs_id=row["paired_photo_fs_id"],
    )


class SqliteRepository:
    def __init__(self, db_path: pathlib.Path) -> None:
        self._db_path = pathlib.Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("DROP INDEX IF EXISTS idx_files_dedup;")
            self._conn.execute("DROP INDEX IF EXISTS idx_files_dedup_v2;")
            self._conn.executescript(_SCHEMA_SQL)
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(scan_jobs)").fetchall()}
            if "defer_my_resources" not in cols:
                self._conn.execute("ALTER TABLE scan_jobs ADD COLUMN defer_my_resources INTEGER NOT NULL DEFAULT 1")
            self._conn.commit()
            self.ensure_default_deferred_rules(DEFAULT_DEFERRED_DIRS, time.time())

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception:
                    pass
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    def _get_rules_unlocked(self) -> dict[str, DirRuleAction]:
        rows = self._conn.execute("SELECT dir_path, action FROM dir_rules").fetchall()
        return {r["dir_path"]: DirRuleAction(r["action"]) for r in rows}

    def upsert_files_batch(self, files: list[CloudFile]) -> int:
        if not files:
            return 0
        with self._lock:
            rules = self._get_rules_unlocked()
            dir_cache: dict[str, str] = {}
            params = []
            for f in files:
                act = dir_cache.get(f.parent_dir)
                if act is None:
                    act = resolve_dir_action(f.parent_dir, rules).value
                    dir_cache[f.parent_dir] = act
                params.append(
                    (
                        f.fs_id,
                        f.path,
                        f.parent_dir,
                        f.filename,
                        f.ext,
                        f.size,
                        f.md5,
                        f.category,
                        1 if f.is_dir else 0,
                        f.local_mtime,
                        f.server_mtime,
                        f.scan_source,
                        f.media_kind.value,
                        f.source_tag.value,
                        f.inferred_ym,
                        f.thumb_url,
                        f.paired_photo_fs_id,
                        act,
                    )
                )
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO cloud_files (
                        fs_id, path, parent_dir, filename, ext, size, md5, category,
                        is_dir, local_mtime, server_mtime, scan_source,
                        media_kind, source_tag, inferred_ym, thumb_url,
                        paired_photo_fs_id, dir_action
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(fs_id) DO UPDATE SET
                        path = excluded.path,
                        parent_dir = excluded.parent_dir,
                        filename = excluded.filename,
                        ext = excluded.ext,
                        size = excluded.size,
                        md5 = CASE WHEN excluded.md5 != '' THEN excluded.md5 ELSE cloud_files.md5 END,
                        category = excluded.category,
                        is_dir = excluded.is_dir,
                        local_mtime = excluded.local_mtime,
                        server_mtime = excluded.server_mtime,
                        scan_source = excluded.scan_source,
                        media_kind = excluded.media_kind,
                        source_tag = CASE
                            WHEN cloud_files.source_tag = 'live_photo_video' THEN 'live_photo_video'
                            ELSE excluded.source_tag
                        END,
                        inferred_ym = excluded.inferred_ym,
                        thumb_url = CASE WHEN excluded.thumb_url != '' THEN excluded.thumb_url ELSE cloud_files.thumb_url END,
                        paired_photo_fs_id = COALESCE(cloud_files.paired_photo_fs_id, excluded.paired_photo_fs_id),
                        dir_action = excluded.dir_action
                    """,
                    params,
                )
            return len(params)

    def get_file_by_fs_id(self, fs_id: int) -> CloudFile | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM cloud_files WHERE fs_id = ?", (fs_id,)).fetchone()
            return _row_to_cloud_file(row) if row else None

    def update_thumb_url(self, fs_id: int, thumb_url: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE cloud_files SET thumb_url = ? WHERE fs_id = ?",
                    (thumb_url, fs_id),
                )

    def list_mov_and_photo_candidates(self) -> list[CloudFile]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM cloud_files
                WHERE is_dir = 0
                  AND (
                    (media_kind = 'video' AND ext = '.mov')
                    OR (media_kind = 'photo' AND ext IN ('.heic', '.heif', '.jpg', '.jpeg'))
                  )
                """
            ).fetchall()
            return [_row_to_cloud_file(r) for r in rows]

    def apply_live_photo_pairs(self, pairs: dict[int, int]) -> int:
        if not pairs:
            return 0
        with self._lock:
            params = [(photo_id, PhotoSourceTag.LIVE_PHOTO_VIDEO.value, video_id) for video_id, photo_id in pairs.items()]
            with self._conn:
                self._conn.executemany(
                    """
                    UPDATE cloud_files
                    SET paired_photo_fs_id = ?, source_tag = ?
                    WHERE fs_id = ?
                    """,
                    params,
                )
            return len(params)

    def create_scan_job(
        self,
        job_id: str,
        mode: ScanMode,
        root_path: str,
        include_videos: bool,
        now_ts: float,
        defer_my_resources: bool = True,
    ) -> ScanJob:
        norm = normalize_posix_path(root_path)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO scan_jobs (job_id, mode, root_path, status, include_videos, defer_my_resources, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        mode.value,
                        norm,
                        ScanJobStatus.RUNNING.value,
                        1 if include_videos else 0,
                        1 if defer_my_resources else 0,
                        now_ts,
                    ),
                )
            job = self.get_scan_job(job_id)
            assert job is not None
            return job

    def _row_to_job(self, row: sqlite3.Row) -> ScanJob:
        return ScanJob(
            job_id=row["job_id"],
            mode=ScanMode(row["mode"]),
            root_path=row["root_path"],
            status=ScanJobStatus(row["status"]),
            include_videos=bool(row["include_videos"]),
            defer_my_resources=bool(row["defer_my_resources"]) if "defer_my_resources" in row.keys() else True,
            total_discovered=int(row["total_discovered"]),
            photos_count=int(row["photos_count"]),
            videos_count=int(row["videos_count"]),
            archives_count=int(row["archives_count"]),
            dirs_scanned=int(row["dirs_scanned"]),
            dirs_failed=int(row["dirs_failed"]),
            last_error=row["last_error"],
            updated_at=float(row["updated_at"]),
        )

    def get_scan_job(self, job_id: str) -> ScanJob | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM scan_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def get_latest_scan_job(self) -> ScanJob | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM scan_jobs ORDER BY rowid DESC LIMIT 1").fetchone()
            return self._row_to_job(row) if row else None

    def update_scan_job(
        self,
        job_id: str,
        *,
        status: ScanJobStatus | None = None,
        last_error: str | None = None,
        updated_at: float | None = None,
    ) -> None:
        sets: list[str] = []
        args: list = []
        if status is not None:
            sets.append("status = ?")
            args.append(status.value)
        if last_error is not None:
            sets.append("last_error = ?")
            args.append(last_error)
        if updated_at is not None:
            sets.append("updated_at = ?")
            args.append(updated_at)
        if not sets:
            return
        args.append(job_id)
        with self._lock:
            with self._conn:
                self._conn.execute(f"UPDATE scan_jobs SET {', '.join(sets)} WHERE job_id = ?", args)

    def refresh_job_counters(self, job_id: str, updated_at: float) -> ScanJob:
        with self._lock:
            counts = self._conn.execute(
                """
                SELECT
                    SUM(CASE WHEN is_dir = 0 AND media_kind IN ('photo','video','archive_suspect') THEN 1 ELSE 0 END) AS total_disc,
                    SUM(CASE WHEN is_dir = 0 AND media_kind = 'photo' THEN 1 ELSE 0 END) AS photos,
                    SUM(CASE WHEN is_dir = 0 AND media_kind = 'video' THEN 1 ELSE 0 END) AS videos,
                    SUM(CASE WHEN is_dir = 0 AND media_kind = 'archive_suspect' THEN 1 ELSE 0 END) AS archives
                FROM cloud_files
                """
            ).fetchone()
            ckpt = self._conn.execute(
                """
                SELECT
                    SUM(CASE WHEN channel = 'tree' AND status = 'done' THEN 1 ELSE 0 END) AS d_done,
                    SUM(CASE WHEN channel = 'tree' AND status = 'failed' THEN 1 ELSE 0 END) AS d_fail
                FROM scan_checkpoints
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE scan_jobs
                    SET total_discovered = ?, photos_count = ?, videos_count = ?, archives_count = ?,
                        dirs_scanned = ?, dirs_failed = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        int(counts["total_disc"] or 0),
                        int(counts["photos"] or 0),
                        int(counts["videos"] or 0),
                        int(counts["archives"] or 0),
                        int(ckpt["d_done"] or 0),
                        int(ckpt["d_fail"] or 0),
                        updated_at,
                        job_id,
                    ),
                )
            job = self.get_scan_job(job_id)
            assert job is not None
            return job

    def upsert_checkpoint(self, checkpoint: ScanCheckpoint) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO scan_checkpoints (job_id, channel, target_key, cursor, status, retry_count, last_error)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id, channel, target_key) DO UPDATE SET
                        cursor = excluded.cursor,
                        status = excluded.status,
                        retry_count = excluded.retry_count,
                        last_error = excluded.last_error
                    """,
                    (
                        checkpoint.job_id,
                        checkpoint.channel,
                        checkpoint.target_key,
                        checkpoint.cursor,
                        checkpoint.status,
                        checkpoint.retry_count,
                        checkpoint.last_error,
                    ),
                )

    def get_checkpoint(self, job_id: str, channel: str, target_key: str) -> ScanCheckpoint | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM scan_checkpoints
                WHERE job_id = ? AND channel = ? AND target_key = ?
                """,
                (job_id, channel, target_key),
            ).fetchone()
            if not row:
                return None
            return ScanCheckpoint(
                job_id=row["job_id"],
                channel=row["channel"],
                target_key=row["target_key"],
                cursor=int(row["cursor"]),
                status=row["status"],
                retry_count=int(row["retry_count"]),
                last_error=row["last_error"],
            )

    def list_checkpoints(self, job_id: str, channel: str, status: str | None = None) -> list[ScanCheckpoint]:
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM scan_checkpoints WHERE job_id = ? AND channel = ? ORDER BY rowid ASC",
                    (job_id, channel),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM scan_checkpoints WHERE job_id = ? AND channel = ? AND status = ? ORDER BY rowid ASC",
                    (job_id, channel, status),
                ).fetchall()
            return [
                ScanCheckpoint(
                    job_id=r["job_id"],
                    channel=r["channel"],
                    target_key=r["target_key"],
                    cursor=int(r["cursor"]),
                    status=r["status"],
                    retry_count=int(r["retry_count"]),
                    last_error=r["last_error"],
                )
                for r in rows
            ]

    def claim_next_pending_tree_dir(self, job_id: str) -> ScanCheckpoint | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM scan_checkpoints
                WHERE job_id = ? AND channel = 'tree' AND status = 'pending'
                ORDER BY rowid ASC LIMIT 1
                """,
                (job_id,),
            ).fetchone()
            if not row:
                return None
            return ScanCheckpoint(
                job_id=row["job_id"],
                channel=row["channel"],
                target_key=row["target_key"],
                cursor=int(row["cursor"]),
                status=row["status"],
                retry_count=int(row["retry_count"]),
                last_error=row["last_error"],
            )

    def reset_failed_tree_dirs(self, job_id: str) -> int:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE scan_checkpoints
                    SET status = 'pending', last_error = ''
                    WHERE job_id = ? AND channel = 'tree' AND status = 'failed'
                    """,
                    (job_id,),
                )
                return cur.rowcount

    def ensure_default_deferred_rules(self, dirs: tuple[str, ...], updated_at: float) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_meta WHERE key = 'default_deferred_dirs_seeded'"
            ).fetchone()
            if row is not None and row["value"] == "1":
                return False
            existing = self._get_rules_unlocked()
            for d in dirs:
                norm = normalize_posix_path(d)
                if norm not in existing:
                    self.set_dir_rule(norm, DirRuleAction.EXCLUDE, updated_at)
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('default_deferred_dirs_seeded', '1')"
                )
            return True

    def set_dir_rule(self, dir_path: str, action: DirRuleAction, updated_at: float) -> None:
        norm = normalize_posix_path(dir_path)
        with self._lock:
            with self._conn:
                if action == DirRuleAction.UNSET:
                    self._conn.execute("DELETE FROM dir_rules WHERE dir_path = ?", (norm,))
                else:
                    self._conn.execute(
                        """
                        INSERT INTO dir_rules (dir_path, action, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(dir_path) DO UPDATE SET
                            action = excluded.action,
                            updated_at = excluded.updated_at
                        """,
                        (norm, action.value, updated_at),
                    )
                rules = self._get_rules_unlocked()
                if norm == "/":
                    distinct_dirs = [
                        r["parent_dir"]
                        for r in self._conn.execute("SELECT DISTINCT parent_dir FROM cloud_files WHERE is_dir = 0").fetchall()
                    ]
                else:
                    distinct_dirs = [
                        r["parent_dir"]
                        for r in self._conn.execute(
                            "SELECT DISTINCT parent_dir FROM cloud_files WHERE is_dir = 0 AND (parent_dir = ? OR parent_dir LIKE ?)",
                            (norm, norm + "/%"),
                        ).fetchall()
                    ]
                if distinct_dirs:
                    updates = [(resolve_dir_action(pd, rules).value, pd) for pd in distinct_dirs]
                    self._conn.executemany(
                        "UPDATE cloud_files SET dir_action = ? WHERE is_dir = 0 AND parent_dir = ?",
                        updates,
                    )

    def get_all_dir_rules(self) -> dict[str, DirRuleAction]:
        with self._lock:
            return self._get_rules_unlocked()

    def get_directory_heatmap(
        self,
        search: str = "",
        limit: int = 200,
        hide_excluded: bool = False,
        depth: int = 0,
    ) -> list[dict]:
        with self._lock:
            rules = self._get_rules_unlocked()
            clauses = ["is_dir = 0", "media_kind IN ('photo', 'video', 'archive_suspect')"]
            params: list = []
            if hide_excluded:
                clauses.append("dir_action != 'exclude'")
            search_clean = search.strip()

            if depth <= 0:
                if search_clean:
                    clauses.append("parent_dir LIKE ?")
                    params.append(f"%{search_clean}%")
                params.append(int(limit))
                rows = self._conn.execute(
                    f"""
                    SELECT
                        parent_dir AS dir_path,
                        COUNT(*) AS total_count,
                        COALESCE(SUM(size), 0) AS total_bytes,
                        SUM(CASE WHEN media_kind = 'photo' THEN 1 ELSE 0 END) AS photo_count,
                        SUM(CASE WHEN media_kind = 'video' THEN 1 ELSE 0 END) AS video_count,
                        SUM(CASE WHEN media_kind = 'archive_suspect' THEN 1 ELSE 0 END) AS archive_count,
                        SUM(CASE WHEN source_tag = 'small_junk' THEN 1 ELSE 0 END) AS small_junk_count
                    FROM cloud_files
                    WHERE {' AND '.join(clauses)}
                    GROUP BY parent_dir
                    ORDER BY total_count DESC, total_bytes DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
                out: list[dict] = []
                for r in rows:
                    dp = r["dir_path"]
                    explicit = rules.get(dp)
                    effective = resolve_dir_action(dp, rules)
                    out.append(
                        {
                            "dir_path": dp,
                            "total_count": int(r["total_count"]),
                            "total_bytes": int(r["total_bytes"]),
                            "photo_count": int(r["photo_count"]),
                            "video_count": int(r["video_count"]),
                            "archive_count": int(r["archive_count"]),
                            "small_junk_count": int(r["small_junk_count"]),
                            "rule_action": explicit.value if explicit else DirRuleAction.UNSET.value,
                            "effective_action": effective.value,
                        }
                    )
                return out

            # Depth-aggregated rollup (e.g. depth=1 -> /我的资源, depth=2 -> /我的资源/示例网课合集)
            rows = self._conn.execute(
                f"""
                SELECT
                    parent_dir,
                    COUNT(*) AS total_count,
                    COALESCE(SUM(size), 0) AS total_bytes,
                    SUM(CASE WHEN media_kind = 'photo' THEN 1 ELSE 0 END) AS photo_count,
                    SUM(CASE WHEN media_kind = 'video' THEN 1 ELSE 0 END) AS video_count,
                    SUM(CASE WHEN media_kind = 'archive_suspect' THEN 1 ELSE 0 END) AS archive_count,
                    SUM(CASE WHEN source_tag = 'small_junk' THEN 1 ELSE 0 END) AS small_junk_count
                FROM cloud_files
                WHERE {' AND '.join(clauses)}
                GROUP BY parent_dir
                """,
                params,
            ).fetchall()

            buckets: dict[str, dict] = {}
            for r in rows:
                parts = [p for p in r["parent_dir"].split("/") if p]
                prefix = "/" + "/".join(parts[:depth]) if parts else "/"
                if search_clean and search_clean.lower() not in prefix.lower():
                    continue
                b = buckets.get(prefix)
                if b is None:
                    b = {
                        "dir_path": prefix,
                        "total_count": 0,
                        "total_bytes": 0,
                        "photo_count": 0,
                        "video_count": 0,
                        "archive_count": 0,
                        "small_junk_count": 0,
                    }
                    buckets[prefix] = b
                b["total_count"] += int(r["total_count"])
                b["total_bytes"] += int(r["total_bytes"])
                b["photo_count"] += int(r["photo_count"])
                b["video_count"] += int(r["video_count"])
                b["archive_count"] += int(r["archive_count"])
                b["small_junk_count"] += int(r["small_junk_count"])

            out = []
            for dp, b in buckets.items():
                explicit = rules.get(dp)
                effective = resolve_dir_action(dp, rules)
                if hide_excluded and effective == DirRuleAction.EXCLUDE:
                    continue
                b["rule_action"] = explicit.value if explicit else DirRuleAction.UNSET.value
                b["effective_action"] = effective.value
                out.append(b)
            out.sort(key=lambda x: (-x["total_count"], -x["total_bytes"], x["dir_path"]))
            return out[: int(limit)]

    def get_overview(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_media,
                    COALESCE(SUM(f.size), 0) AS total_bytes,
                    SUM(CASE WHEN f.media_kind = 'photo' THEN 1 ELSE 0 END) AS photos_count,
                    SUM(CASE WHEN f.media_kind = 'video' THEN 1 ELSE 0 END) AS videos_count,
                    SUM(CASE WHEN f.media_kind = 'archive_suspect' THEN 1 ELSE 0 END) AS archives_count,
                    SUM(CASE WHEN f.source_tag = 'live_photo_video' THEN 1 ELSE 0 END) AS live_photos_count,
                    SUM(CASE WHEN f.dir_action = 'exclude' OR d.status IN ('ignore', 'duplicate_skip') THEN 1 ELSE 0 END) AS excluded_or_skipped_count,
                    SUM(CASE WHEN d.status = 'duplicate_skip' THEN 1 ELSE 0 END) AS duplicate_skip_count,
                    SUM(CASE WHEN f.dir_action != 'exclude' AND COALESCE(d.status, 'pending') IN ('pending', 'keep') THEN 1 ELSE 0 END) AS effective_keep_count,
                    COALESCE(SUM(CASE WHEN f.dir_action != 'exclude' AND COALESCE(d.status, 'pending') IN ('pending', 'keep') THEN f.size ELSE 0 END), 0) AS effective_keep_bytes,
                    SUM(CASE WHEN d.status = 'keep' AND f.dir_action != 'exclude' THEN 1 ELSE 0 END) AS explicit_keep_count
                FROM cloud_files f
                LEFT JOIN photo_decisions d ON d.fs_id = f.fs_id
                WHERE f.is_dir = 0 AND f.media_kind IN ('photo', 'video', 'archive_suspect')
                """
            ).fetchone()
            dir_cnt = self._conn.execute(
                "SELECT COUNT(DISTINCT parent_dir) AS c FROM cloud_files WHERE is_dir = 0 AND media_kind IN ('photo', 'video', 'archive_suspect')"
            ).fetchone()
            return {
                "total_media": int(row["total_media"] or 0),
                "total_bytes": int(row["total_bytes"] or 0),
                "photos_count": int(row["photos_count"] or 0),
                "videos_count": int(row["videos_count"] or 0),
                "archives_count": int(row["archives_count"] or 0),
                "live_photos_count": int(row["live_photos_count"] or 0),
                "excluded_or_skipped_count": int(row["excluded_or_skipped_count"] or 0),
                "duplicate_skip_count": int(row["duplicate_skip_count"] or 0),
                "effective_keep_count": int(row["effective_keep_count"] or 0),
                "effective_keep_bytes": int(row["effective_keep_bytes"] or 0),
                "explicit_keep_count": int(row["explicit_keep_count"] or 0),
                "directories_with_media": int(dir_cnt["c"] or 0),
            }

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
        with self._lock:
            clauses = ["f.is_dir = 0", "f.media_kind IN ('photo', 'video', 'archive_suspect')"]
            params: list = []

            if media_kind:
                clauses.append("f.media_kind = ?")
                params.append(media_kind)
            if source_tag:
                clauses.append("f.source_tag = ?")
                params.append(source_tag)
            if dir_prefix:
                norm_dir = normalize_posix_path(dir_prefix)
                if norm_dir != "/":
                    clauses.append("(f.parent_dir = ? OR f.parent_dir LIKE ?)")
                    params.extend([norm_dir, norm_dir + "/%"])
            if inferred_ym:
                clauses.append("f.inferred_ym = ?")
                params.append(inferred_ym)
            if min_size > 0:
                clauses.append("f.size >= ?")
                params.append(int(min_size))
            if search.strip():
                clauses.append("(f.filename LIKE ? OR f.path LIKE ?)")
                pat = f"%{search.strip()}%"
                params.extend([pat, pat])
            if only_effective:
                clauses.append("f.dir_action != 'exclude'")
                clauses.append("COALESCE(d.status, 'pending') IN ('pending', 'keep')")
            if decision:
                clauses.append("COALESCE(d.status, 'pending') = ?")
                params.append(decision)

            where_sql = " AND ".join(clauses)
            join_sql = "LEFT JOIN photo_decisions d ON d.fs_id = f.fs_id" if (decision or only_effective) else ""

            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM cloud_files f {join_sql} WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"] or 0)

            page = max(1, int(page))
            page_size = max(1, min(200, int(page_size)))
            offset = (page - 1) * page_size

            rows = self._conn.execute(
                f"""
                SELECT f.*, COALESCE(d.status, 'pending') AS decision_status, d.primary_fs_id
                FROM cloud_files f
                LEFT JOIN photo_decisions d ON d.fs_id = f.fs_id
                WHERE {where_sql}
                ORDER BY f.server_mtime DESC, f.fs_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

            items = [
                {
                    "fs_id": int(r["fs_id"]),
                    "path": r["path"],
                    "parent_dir": r["parent_dir"],
                    "filename": r["filename"],
                    "ext": r["ext"],
                    "size": int(r["size"]),
                    "md5": r["md5"],
                    "category": int(r["category"]),
                    "local_mtime": int(r["local_mtime"]),
                    "server_mtime": int(r["server_mtime"]),
                    "scan_source": r["scan_source"],
                    "media_kind": r["media_kind"],
                    "source_tag": r["source_tag"],
                    "inferred_ym": r["inferred_ym"],
                    "paired_photo_fs_id": r["paired_photo_fs_id"],
                    "dir_action": r["dir_action"],
                    "decision_status": r["decision_status"],
                    "primary_fs_id": r["primary_fs_id"],
                }
                for r in rows
            ]
            return {"total": total, "page": page, "page_size": page_size, "items": items}

    def set_media_decisions(
        self,
        fs_ids: list[int],
        status: DecisionStatus,
        updated_at: float,
        primary_fs_id: int | None = None,
    ) -> int:
        if not fs_ids:
            return 0
        with self._lock:
            params = [(int(fid), status.value, primary_fs_id, updated_at) for fid in fs_ids]
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO photo_decisions (fs_id, status, primary_fs_id, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(fs_id) DO UPDATE SET
                        status = excluded.status,
                        primary_fs_id = excluded.primary_fs_id,
                        updated_at = excluded.updated_at
                    """,
                    params,
                )
            return len(params)

    def get_dedup_summary(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS group_count,
                    COALESCE(SUM(cnt), 0) AS total_dup_files,
                    COALESCE(SUM(cnt - 1), 0) AS redundant_files,
                    COALESCE(SUM((cnt - 1) * size), 0) AS wasted_bytes
                FROM (
                    SELECT md5, size, COUNT(*) AS cnt
                    FROM cloud_files
                    WHERE is_dir = 0 AND md5 != '' AND size > 0
                      AND dir_action != 'exclude'
                      AND media_kind IN ('photo', 'video', 'archive_suspect')
                    GROUP BY md5, size
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()
            skipped_row = self._conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM photo_decisions d
                INNER JOIN cloud_files f ON f.fs_id = d.fs_id
                WHERE d.status = 'duplicate_skip'
                  AND f.is_dir = 0
                  AND f.dir_action != 'exclude'
                  AND f.media_kind IN ('photo', 'video', 'archive_suspect')
                """
            ).fetchone()
            return {
                "group_count": int(row["group_count"] or 0),
                "total_dup_files": int(row["total_dup_files"] or 0),
                "redundant_files": int(row["redundant_files"] or 0),
                "already_skipped": int(skipped_row["c"] or 0),
                "wasted_bytes": int(row["wasted_bytes"] or 0),
            }

    def get_dedup_groups(self, page: int = 1, page_size: int = 50) -> dict:
        with self._lock:
            rules = self._get_rules_unlocked()
            summary = self.get_dedup_summary()
            page = max(1, int(page))
            page_size = max(1, min(100, int(page_size)))
            offset = (page - 1) * page_size

            grp_rows = self._conn.execute(
                """
                SELECT md5, size, COUNT(*) AS cnt
                FROM cloud_files
                WHERE is_dir = 0 AND md5 != '' AND size > 0
                  AND dir_action != 'exclude'
                  AND media_kind IN ('photo', 'video', 'archive_suspect')
                GROUP BY md5, size
                HAVING COUNT(*) > 1
                ORDER BY (COUNT(*) - 1) * size DESC, cnt DESC, md5 ASC
                LIMIT ? OFFSET ?
                """,
                (page_size, offset),
            ).fetchall()

            groups: list[dict] = []
            for g in grp_rows:
                md5 = g["md5"]
                size = int(g["size"])
                file_rows = self._conn.execute(
                    """
                    SELECT f.*, COALESCE(d.status, 'pending') AS decision_status, d.primary_fs_id
                    FROM cloud_files f
                    LEFT JOIN photo_decisions d ON d.fs_id = f.fs_id
                    WHERE f.is_dir = 0 AND f.md5 = ? AND f.size = ?
                      AND f.dir_action != 'exclude'
                      AND f.media_kind IN ('photo', 'video', 'archive_suspect')
                    ORDER BY f.fs_id ASC
                    """,
                    (md5, size),
                ).fetchall()
                cloud_objs = [_row_to_cloud_file(r) for r in file_rows]
                # If a user/auto decision already selected a keep primary in this group, reflect it
                explicit_keep = [int(r["fs_id"]) for r in file_rows if r["decision_status"] == "keep"]
                primary_id = explicit_keep[0] if explicit_keep else choose_primary_fs_id(cloud_objs, rules)
                groups.append(
                    {
                        "dedup_key": f"{md5.lower()}:{size}",
                        "md5": md5,
                        "size": size,
                        "count": len(file_rows),
                        "wasted_bytes": (len(file_rows) - 1) * size,
                        "primary_fs_id": primary_id,
                        "items": [
                            {
                                "fs_id": int(r["fs_id"]),
                                "path": r["path"],
                                "parent_dir": r["parent_dir"],
                                "filename": r["filename"],
                                "source_tag": r["source_tag"],
                                "dir_action": r["dir_action"],
                                "decision_status": r["decision_status"],
                                "is_primary": int(r["fs_id"]) == primary_id,
                            }
                            for r in file_rows
                        ],
                    }
                )
            return {
                "summary": summary,
                "page": page,
                "page_size": page_size,
                "total": summary["group_count"],
                "groups": groups,
            }

    def apply_auto_dedup_decisions(self, updated_at: float) -> dict:
        with self._lock:
            rules = self._get_rules_unlocked()
            rows = self._conn.execute(
                """
                SELECT f.*
                FROM cloud_files f
                INNER JOIN (
                    SELECT md5, size
                    FROM cloud_files
                    WHERE is_dir = 0 AND md5 != '' AND size > 0
                      AND dir_action != 'exclude'
                      AND media_kind IN ('photo', 'video', 'archive_suspect')
                    GROUP BY md5, size
                    HAVING COUNT(*) > 1
                ) g ON f.md5 = g.md5 AND f.size = g.size
                WHERE f.is_dir = 0
                  AND f.dir_action != 'exclude'
                  AND f.media_kind IN ('photo', 'video', 'archive_suspect')
                ORDER BY f.md5 ASC, f.size ASC, f.fs_id ASC
                """
            ).fetchall()

            grouped: dict[tuple[str, int], list[CloudFile]] = {}
            for r in rows:
                cf = _row_to_cloud_file(r)
                grouped.setdefault((cf.md5, cf.size), []).append(cf)

            decision_rows: list[tuple] = []
            primary_kept = 0
            duplicates_skipped = 0
            for _key, items in grouped.items():
                primary_id = choose_primary_fs_id(items, rules)
                for item in items:
                    if item.fs_id == primary_id:
                        decision_rows.append((item.fs_id, DecisionStatus.KEEP.value, primary_id, updated_at))
                        primary_kept += 1
                    else:
                        decision_rows.append((item.fs_id, DecisionStatus.DUPLICATE_SKIP.value, primary_id, updated_at))
                        duplicates_skipped += 1

            if decision_rows:
                with self._conn:
                    self._conn.executemany(
                        """
                        INSERT INTO photo_decisions (fs_id, status, primary_fs_id, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(fs_id) DO UPDATE SET
                            status = excluded.status,
                            primary_fs_id = excluded.primary_fs_id,
                            updated_at = excluded.updated_at
                        """,
                        decision_rows,
                    )
            return {
                "groups_processed": len(grouped),
                "primary_kept": primary_kept,
                "duplicates_skipped": duplicates_skipped,
            }

    def iter_export_rows(self, scope: str = "keep") -> list[dict]:
        with self._lock:
            where = "f.is_dir = 0 AND f.media_kind IN ('photo', 'video', 'archive_suspect')"
            if scope == "keep":
                where += " AND f.dir_action != 'exclude' AND COALESCE(d.status, 'pending') IN ('pending', 'keep')"
            rows = self._conn.execute(
                f"""
                SELECT f.fs_id, f.path, f.parent_dir, f.filename, f.ext, f.size, f.md5,
                       f.media_kind, f.source_tag, f.inferred_ym, f.local_mtime, f.server_mtime,
                       f.paired_photo_fs_id, f.dir_action,
                       COALESCE(d.status, 'pending') AS decision_status, d.primary_fs_id
                FROM cloud_files f
                LEFT JOIN photo_decisions d ON d.fs_id = f.fs_id
                WHERE {where}
                ORDER BY f.inferred_ym ASC, f.path ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def _row_to_archive_job(self, row: sqlite3.Row) -> ArchiveJob:
        return ArchiveJob(
            job_id=row["job_id"],
            target_root=row["target_root"],
            layout=ArchiveLayout(row["layout"]),
            status=ArchiveJobStatus(row["status"]),
            total_items=int(row["total_items"]),
            total_bytes=int(row["total_bytes"]),
            done_items=int(row["done_items"]),
            skipped_existing_items=int(row["skipped_existing_items"]),
            failed_items=int(row["failed_items"]),
            renamed_collisions=int(row["renamed_collisions"]),
            last_error=row["last_error"],
            updated_at=float(row["updated_at"]),
        )

    def create_archive_job(
        self,
        job_id: str,
        target_root: str,
        layout: ArchiveLayout,
        total_items: int,
        total_bytes: int,
        renamed_collisions: int,
        now_ts: float,
    ) -> ArchiveJob:
        norm = normalize_posix_path(target_root)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO archive_jobs (
                        job_id, target_root, layout, status, total_items, total_bytes,
                        renamed_collisions, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        norm,
                        layout.value,
                        ArchiveJobStatus.RUNNING.value,
                        int(total_items),
                        int(total_bytes),
                        int(renamed_collisions),
                        now_ts,
                    ),
                )
            job = self.get_archive_job(job_id)
            assert job is not None
            return job

    def create_archive_job_with_items(
        self,
        job_id: str,
        target_root: str,
        layout: ArchiveLayout,
        total_items: int,
        total_bytes: int,
        renamed_collisions: int,
        now_ts: float,
        items: list[ArchiveItem],
    ) -> ArchiveJob:
        norm = normalize_posix_path(target_root)
        item_params = [
            (it.job_id, it.fs_id, it.src_path, it.dest_dir, it.target_name, it.size, it.status, it.retries, it.last_error)
            for it in items
        ]
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO archive_jobs (
                        job_id, target_root, layout, status, total_items, total_bytes,
                        renamed_collisions, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        norm,
                        layout.value,
                        ArchiveJobStatus.RUNNING.value,
                        int(total_items),
                        int(total_bytes),
                        int(renamed_collisions),
                        now_ts,
                    ),
                )
                if item_params:
                    self._conn.executemany(
                        """
                        INSERT OR REPLACE INTO archive_items (
                            job_id, fs_id, src_path, dest_dir, target_name, size, status, retries, last_error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        item_params,
                    )
            job = self.get_archive_job(job_id)
            assert job is not None
            return job

    def count_archive_items(self, job_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM archive_items WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return int(row["cnt"] or 0)

    def get_archive_job(self, job_id: str) -> ArchiveJob | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM archive_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_archive_job(row) if row else None

    def get_latest_archive_job(self) -> ArchiveJob | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM archive_jobs ORDER BY rowid DESC LIMIT 1").fetchone()
            return self._row_to_archive_job(row) if row else None

    def update_archive_job(
        self,
        job_id: str,
        *,
        status: ArchiveJobStatus | None = None,
        last_error: str | None = None,
        updated_at: float | None = None,
    ) -> None:
        sets: list[str] = []
        args: list = []
        if status is not None:
            sets.append("status = ?")
            args.append(status.value)
        if last_error is not None:
            sets.append("last_error = ?")
            args.append(last_error)
        if updated_at is not None:
            sets.append("updated_at = ?")
            args.append(updated_at)
        if not sets:
            return
        args.append(job_id)
        with self._lock:
            with self._conn:
                self._conn.execute(f"UPDATE archive_jobs SET {', '.join(sets)} WHERE job_id = ?", args)

    def refresh_archive_counters(self, job_id: str, updated_at: float) -> ArchiveJob:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_cnt,
                    SUM(CASE WHEN status = 'skipped_existing' THEN 1 ELSE 0 END) AS skip_cnt,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail_cnt
                FROM archive_items
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE archive_jobs
                    SET done_items = ?, skipped_existing_items = ?, failed_items = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        int(row["done_cnt"] or 0),
                        int(row["skip_cnt"] or 0),
                        int(row["fail_cnt"] or 0),
                        updated_at,
                        job_id,
                    ),
                )
            job = self.get_archive_job(job_id)
            assert job is not None
            return job

    def create_archive_job_with_items(
        self,
        job_id: str,
        target_root: str,
        layout: ArchiveLayout,
        total_items: int,
        total_bytes: int,
        renamed_collisions: int,
        now_ts: float,
        items: list[ArchiveItem],
    ) -> ArchiveJob:
        norm = normalize_posix_path(target_root)
        item_params = [
            (it.job_id, it.fs_id, it.src_path, it.dest_dir, it.target_name, it.size, it.status, it.retries, it.last_error)
            for it in items
        ]
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO archive_jobs (
                        job_id, target_root, layout, status, total_items, total_bytes,
                        renamed_collisions, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        norm,
                        layout.value,
                        ArchiveJobStatus.RUNNING.value,
                        int(total_items),
                        int(total_bytes),
                        int(renamed_collisions),
                        now_ts,
                    ),
                )
                if item_params:
                    self._conn.executemany(
                        """
                        INSERT OR REPLACE INTO archive_items (
                            job_id, fs_id, src_path, dest_dir, target_name, size, status, retries, last_error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        item_params,
                    )
            job = self.get_archive_job(job_id)
            assert job is not None
            return job

    def count_archive_items(self, job_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM archive_items WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return int(row["cnt"] or 0)

    def insert_archive_items_batch(self, items: list[ArchiveItem]) -> int:
        if not items:
            return 0
        with self._lock:
            params = [
                (it.job_id, it.fs_id, it.src_path, it.dest_dir, it.target_name, it.size, it.status, it.retries, it.last_error)
                for it in items
            ]
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO archive_items (
                        job_id, fs_id, src_path, dest_dir, target_name, size, status, retries, last_error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    params,
                )
            return len(params)

    def claim_pending_archive_items(self, job_id: str, limit: int = 50) -> list[ArchiveItem]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM archive_items
                WHERE job_id = ? AND status = 'pending'
                ORDER BY rowid ASC LIMIT ?
                """,
                (job_id, int(limit)),
            ).fetchall()
            return [
                ArchiveItem(
                    job_id=r["job_id"],
                    fs_id=int(r["fs_id"]),
                    src_path=r["src_path"],
                    dest_dir=r["dest_dir"],
                    target_name=r["target_name"],
                    size=int(r["size"]),
                    status=r["status"],
                    retries=int(r["retries"]),
                    last_error=r["last_error"],
                )
                for r in rows
            ]

    def update_archive_items_status(self, job_id: str, updates: list[tuple[int, str, str]]) -> int:
        if not updates:
            return 0
        with self._lock:
            params = [
                (status, err, 1 if status == "failed" else 0, job_id, int(fs_id))
                for fs_id, status, err in updates
            ]
            with self._conn:
                self._conn.executemany(
                    """
                    UPDATE archive_items
                    SET status = ?, last_error = ?, retries = retries + ?
                    WHERE job_id = ? AND fs_id = ?
                    """,
                    params,
                )
            return len(params)

    def reset_failed_archive_items(self, job_id: str) -> int:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE archive_items
                    SET status = 'pending', last_error = ''
                    WHERE job_id = ? AND status = 'failed'
                    """,
                    (job_id,),
                )
                return cur.rowcount

    def list_failed_archive_items(self, job_id: str, limit: int = 50) -> list[ArchiveItem]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM archive_items
                WHERE job_id = ? AND status = 'failed'
                ORDER BY rowid ASC LIMIT ?
                """,
                (job_id, int(limit)),
            ).fetchall()
            return [
                ArchiveItem(
                    job_id=r["job_id"],
                    fs_id=int(r["fs_id"]),
                    src_path=r["src_path"],
                    dest_dir=r["dest_dir"],
                    target_name=r["target_name"],
                    size=int(r["size"]),
                    status=r["status"],
                    retries=int(r["retries"]),
                    last_error=r["last_error"],
                )
                for r in rows
            ]
