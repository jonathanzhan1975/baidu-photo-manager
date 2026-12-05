"""Read-only Baidu Netdisk web Cookie HTTP client."""
from __future__ import annotations

import json
import time
from urllib.parse import urljoin, urlparse

import httpx

from baidu_photo_manager.domain.models import (
    BaiduApiError,
    CloudFile,
    CopyItemResult,
    FileMetaResult,
    QuotaInfo,
    RateLimitedError,
)
from baidu_photo_manager.domain.parser import (
    check_baidu_errno,
    normalize_posix_path,
    parse_category_list_response,
    parse_dir_list_response,
    parse_filemetas_response,
    parse_quota,
)

BASE_URL = "https://pan.baidu.com"
ALLOWED_THUMB_HOST_SUFFIXES = (".baidu.com", ".bdimg.com", ".baidupcs.com")
_MAX_THUMB_BYTES = 5 * 1024 * 1024
_MAX_THUMB_REDIRECTS = 3

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://pan.baidu.com/disk/home",
    "Accept": "application/json, text/plain, */*",
}


class BaiduCookieClient:
    """Baidu Netdisk client using local web BDUSS + STOKEN cookies (read + Phase 3 safe copy)."""

    def __init__(
        self,
        bduss: str,
        stoken: str,
        *,
        timeout: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._cookies = {"BDUSS": bduss.strip(), "STOKEN": stoken.strip()}
        self._bdstoken: str = ""
        self._client = httpx.Client(
            base_url=BASE_URL,
            headers=_DEFAULT_HEADERS,
            cookies=self._cookies,
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )
        self._thumb_client = httpx.Client(
            headers={
                "User-Agent": _DEFAULT_HEADERS["User-Agent"],
                "Accept": "image/*,*/*;q=0.8",
            },
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()
        self._thumb_client.close()

    def _request_json(
        self,
        method: str,
        path: str,
        params: dict,
        data: dict | None = None,
    ) -> dict:
        for attempt in range(3):
            try:
                if method == "GET":
                    resp = self._client.get(path, params=params)
                else:
                    resp = self._client.post(path, params=params, data=data)
            except httpx.RequestError as exc:
                raise BaiduApiError(-1, f"HTTP {method} {path} network error: {type(exc).__name__}") from exc

            if resp.status_code == 429:
                raise RateLimitedError(429, "HTTP 429 Too Many Requests from Baidu Netdisk")
            if resp.status_code >= 500 and attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise BaiduApiError(
                    resp.status_code,
                    f"HTTP {method} {path} failed (status={resp.status_code})",
                ) from exc
            return resp.json()
        raise BaiduApiError(-1, f"HTTP {method} {path} failed after retries")

    def _get_json(self, path: str, params: dict) -> dict:
        return self._request_json("GET", path, params)

    def _post_json(self, path: str, params: dict, data: dict) -> dict:
        return self._request_json("POST", path, params, data=data)

    def _get_bdstoken(self, force_refresh: bool = False) -> str:
        if self._bdstoken and not force_refresh:
            return self._bdstoken
        payload = self._get_json(
            "/api/gettemplatevariable",
            {"fields": '["bdstoken"]'},
        )
        check_baidu_errno(payload)
        token = str((payload.get("result") or {}).get("bdstoken") or "").strip()
        if not token:
            raise BaiduApiError(-1, "Failed to retrieve bdstoken from Baidu web session")
        self._bdstoken = token
        return token

    def get_quota(self) -> QuotaInfo:
        payload = self._get_json(
            "/api/quota",
            {"checkexpire": 1, "checkfree": 1, "web": 1, "clienttype": 0},
        )
        return parse_quota(payload)

    def list_category(
        self,
        category: int,
        start: int = 0,
        num: int = 1000,
    ) -> tuple[list[CloudFile], bool]:
        req_num = max(1, int(num))
        page = (max(0, int(start)) // req_num) + 1
        payload = self._get_json(
            "/api/categorylist",
            {
                "category": int(category),
                "page": page,
                "num": req_num,
                "order": "time",
                "desc": 1,
                "web": 1,
                "clienttype": 0,
                "channel": "chunlei",
            },
        )
        return parse_category_list_response(
            payload,
            scan_source=f"category:{category}",
            requested_num=req_num,
        )

    def list_dir(
        self,
        dir_path: str,
        start: int = 0,
        num: int = 1000,
    ) -> tuple[list[CloudFile], bool]:
        norm = normalize_posix_path(dir_path)
        req_num = max(1, int(num))
        page = (max(0, int(start)) // req_num) + 1
        payload = self._get_json(
            "/api/list",
            {
                "dir": norm,
                "page": page,
                "num": req_num,
                "order": "name",
                "desc": 0,
                "web": 1,
                "folder": 0,
                "clienttype": 0,
                "channel": "chunlei",
            },
        )
        return parse_dir_list_response(payload, scan_source="tree", requested_num=req_num)

    def get_file_metas(self, fs_ids: list[int]) -> dict[int, FileMetaResult]:
        if not fs_ids:
            return {}
        fsids_json = "[" + ",".join(str(int(x)) for x in fs_ids) + "]"
        payload = self._get_json(
            "/api/filemetas",
            {
                "fsids": fsids_json,
                "thumb": 1,
                "dlink": 0,
                "extra": 1,
                "needmedia": 1,
                "web": 1,
                "clienttype": 0,
            },
        )
        return parse_filemetas_response(payload)

    @staticmethod
    def _validate_thumb_url(url: str) -> str:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not any(
            host == suf.lstrip(".") or host.endswith(suf) for suf in ALLOWED_THUMB_HOST_SUFFIXES
        ):
            raise ValueError(f"Blocked non-HTTPS or non-Baidu thumbnail URL host: {host!r}")
        return url

    def fetch_thumbnail_bytes(self, url: str) -> bytes:
        cur_url = self._validate_thumb_url(url)
        for _ in range(_MAX_THUMB_REDIRECTS + 1):
            try:
                with self._thumb_client.stream("GET", cur_url) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("location") or ""
                        if not location:
                            raise ValueError("Thumbnail redirect missing Location header")
                        cur_url = self._validate_thumb_url(urljoin(cur_url, location))
                        continue
                    resp.raise_for_status()
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > _MAX_THUMB_BYTES:
                            raise ValueError("Thumbnail exceeds 5 MB size limit")
                        chunks.append(chunk)
                    return b"".join(chunks)
            except httpx.HTTPStatusError as exc:
                raise BaiduApiError(
                    exc.response.status_code,
                    f"Thumbnail HTTP fetch failed (status={exc.response.status_code})",
                ) from exc
            except httpx.RequestError as exc:
                raise BaiduApiError(-1, f"Thumbnail HTTP network error: {type(exc).__name__}") from exc
        raise ValueError("Too many thumbnail redirects")

    def create_dir(self, dir_path: str) -> bool:
        norm = normalize_posix_path(dir_path)
        token = self._get_bdstoken()
        payload = self._post_json(
            "/api/create",
            params={
                "a": "commit",
                "channel": "chunlei",
                "web": 1,
                "app_id": 250528,
                "clienttype": 0,
                "bdstoken": token,
            },
            data={"isdir": "1", "path": norm, "block_list": "[]", "rtype": "0"},
        )
        errno = int(payload.get("errno", -1))
        if errno in {0, -8, 40}:
            return True
        check_baidu_errno(payload)
        return True

    def _poll_task(self, taskid: str, token: str) -> dict:
        for _ in range(60):
            res = self._post_json(
                "/share/taskquery",
                params={"taskid": str(taskid), "channel": "chunlei", "web": 1, "clienttype": 0, "bdstoken": token},
                data={},
            )
            check_baidu_errno(res)
            status = str(res.get("status") or "").lower()
            if status in {"success", "failed"}:
                return res
            if res.get("task_errno") is not None and status not in {"running", "pending"}:
                return res
            time.sleep(0.5)
        raise BaiduApiError(-1, f"Baidu async copy task {taskid} timed out")

    def copy_files(self, specs: list[dict]) -> list[CopyItemResult]:
        if not specs:
            return []
        token = self._get_bdstoken()
        filelist = [
            {
                "path": s["src_path"],
                "dest": s["dest_dir"],
                "newname": s["target_name"],
                "ondup": "skip",
            }
            for s in specs
        ]
        payload = self._post_json(
            "/api/filemanager",
            params={
                "opera": "copy",
                "async": 2,
                "onnest": "fail",
                "channel": "chunlei",
                "web": 1,
                "clienttype": 0,
                "bdstoken": token,
            },
            data={"filelist": json.dumps(filelist, ensure_ascii=False)},
        )
        errno = int(payload.get("errno", -1))
        if errno not in {0, 12}:
            check_baidu_errno(payload)

        batch_fail_errno = errno
        if errno == 0 and payload.get("taskid"):
            task_res = self._poll_task(str(payload["taskid"]), token)
            task_status = str(task_res.get("status") or "").lower()
            raw_task_errno = task_res.get("task_errno")
            task_errno = int(raw_task_errno) if raw_task_errno is not None else (0 if task_status == "success" else -1)
            info_list = task_res.get("list") or task_res.get("info") or []
            if task_errno not in {0, 12} and not info_list:
                check_baidu_errno({"errno": task_errno, "errmsg": task_res.get("errmsg", "async copy failed")})
            payload_info = info_list
            batch_fail_errno = task_errno
        else:
            payload_info = payload.get("info") or []

        by_path: dict[str, dict] = {}
        for entry in payload_info:
            if not isinstance(entry, dict):
                continue
            entry_path = entry.get("path") or entry.get("from")
            if entry_path:
                by_path[normalize_posix_path(str(entry_path))] = entry

        matched_in_batch = sum(
            1 for s in specs if normalize_posix_path(s["src_path"]) in by_path
        )
        if errno == 0 and payload.get("taskid"):
            batch_ok = (batch_fail_errno == 0 and task_status != "failed") or (
                batch_fail_errno in {12, -30} and matched_in_batch > 0
            )
        else:
            batch_ok = (batch_fail_errno == 0) or (
                batch_fail_errno in {12, -30} and matched_in_batch > 0
            )

        results: list[CopyItemResult] = []
        for s in specs:
            src = normalize_posix_path(s["src_path"])
            entry = by_path.get(src)
            if entry is None:
                results.append(
                    CopyItemResult(
                        src_path=src,
                        status="done" if batch_ok else "failed",
                        errno=0 if batch_ok else batch_fail_errno,
                        message="" if batch_ok else f"batch errno={batch_fail_errno}",
                    )
                )
                continue
            raw_err = entry.get("errno") if entry.get("errno") is not None else entry.get("error_code")
            item_errno = int(raw_err or 0)
            if item_errno == 0:
                results.append(CopyItemResult(src_path=src, status="done", errno=0))
            elif item_errno == -8:
                results.append(CopyItemResult(src_path=src, status="skipped_existing", errno=-8, message="already exists"))
            else:
                results.append(
                    CopyItemResult(
                        src_path=src,
                        status="failed",
                        errno=item_errno,
                        message=str(entry.get("errmsg") or f"errno={item_errno}"),
                    )
                )
        return results
