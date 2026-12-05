"""Local UTF-8 credential storage with strict masked status output."""
from __future__ import annotations

import json
import pathlib
import threading

from baidu_photo_manager.domain.parser import mask_secret


class LocalCredentialStore:
    def __init__(self, data_dir: pathlib.Path) -> None:
        self._path = pathlib.Path(data_dir) / "credentials.json"
        self._lock = threading.RLock()

    def save(self, bduss: str, stoken: str) -> None:
        bduss_clean = bduss.strip()
        stoken_clean = stoken.strip()
        if not bduss_clean or not stoken_clean:
            raise ValueError("BDUSS and STOKEN must both be non-empty")
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"mode": "cookie", "bduss": bduss_clean, "stoken": stoken_clean}
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def load(self) -> tuple[str, str] | None:
        with self._lock:
            if not self._path.is_file():
                return None
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                bduss = str(data.get("bduss") or "").strip()
                stoken = str(data.get("stoken") or "").strip()
                if bduss and stoken:
                    return bduss, stoken
                return None
            except Exception:
                return None

    def get_masked_status(self) -> dict:
        creds = self.load()
        if creds is None:
            return {
                "configured": False,
                "mode": "cookie",
                "bduss_masked": "",
                "stoken_masked": "",
            }
        bduss, stoken = creds
        return {
            "configured": True,
            "mode": "cookie",
            "bduss_masked": mask_secret(bduss),
            "stoken_masked": mask_secret(stoken),
        }
