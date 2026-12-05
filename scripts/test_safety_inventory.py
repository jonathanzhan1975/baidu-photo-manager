"""Read-only safety audit & credential redaction gate (inspired by Checkmate fairness-inventory)."""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
import tempfile

if not __debug__:
    raise SystemExit("Safety audit requires Python assertions enabled.")

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC_PKG = ROOT / "src" / "baidu_photo_manager"


def _scan_sources(src_dir: pathlib.Path, inventory: dict) -> dict:
    allowed_paths = {ep["path"] for ep in inventory["allowed_baidu_endpoints"]}
    forbidden_tokens = [t.lower() for t in inventory["forbidden_write_tokens"]]

    discovered_api_paths: set[str] = set()
    for py_file in sorted(src_dir.rglob("*.py")):
        rel_posix = py_file.relative_to(src_dir).as_posix()
        text = py_file.read_text(encoding="utf-8")
        low = text.lower()
        for tok in forbidden_tokens:
            if tok in low:
                raise AssertionError(f"{rel_posix}: forbidden write token '{tok}' found")

        # Check external Baidu URLs anywhere in src/, and all /api/* or /share/* strings in adapters/
        if rel_posix.startswith("adapters/") or "pan.baidu.com" in text:
            for match in re.findall(r'["\'](?:https?://pan\.baidu\.com)?(/(?:api|share)/[a-zA-Z0-9_/?=&-]+)["\']', text):
                path_only = match.split("?")[0]
                if path_only not in allowed_paths:
                    raise AssertionError(
                        f"{rel_posix}: unlisted Baidu endpoint '{match}' (allowed: {sorted(allowed_paths)})"
                    )
                discovered_api_paths.add(path_only)

        # Ensure filemetas never requests download link (dlink=1)
        if "/api/filemetas" in text:
            assert '"dlink": 1' not in text and "'dlink': 1" not in text and "dlink=1" not in text, (
                f"{rel_posix}: dlink=1 is forbidden"
            )

        # Ensure /api/create is strictly directory-only (isdir="1")
        if "/api/create" in text:
            assert '"isdir": "1"' in text or "'isdir': '1'" in text, (
                f"{rel_posix}: /api/create must specify isdir='1' (directories only)"
            )
            assert '"isdir": "0"' not in text and "'isdir': '0'" not in text, (
                f"{rel_posix}: /api/create with isdir='0' is forbidden"
            )

        # Ensure /api/filemanager is strictly copy-only ("opera": "copy")
        if "/api/filemanager" in text:
            assert '"opera": "copy"' in text or "'opera': 'copy'" in text, (
                f"{rel_posix}: /api/filemanager must specify opera='copy' only"
            )

    return {"discoveredEndpoints": sorted(discovered_api_paths)}


def _negative_write_self_test(inventory: dict) -> None:
    with tempfile.TemporaryDirectory(prefix="bpm-safety-") as td:
        tmp_src = pathlib.Path(td) / "src"
        shutil.copytree(ROOT / "src", tmp_src)
        bad_file = tmp_src / "baidu_photo_manager" / "_bad_write.py"
        bad_cases = [
            ('URL = "https://pan.baidu.com/api/filemanager?opera=delete"\n', "opera=delete"),
            ('URL = "/api/filemanager"; PARAMS = {"opera": "move"}\n', "opera=move"),
            ('URL = "https://pan.baidu.com/api/filemanager"; PARAMS = {"opera": "rename"}\n', "opera=rename"),
            ('URL = "https://pan.baidu.com/api/unknown_endpoint"\n', "unlisted /api/ endpoint"),
        ]
        for snippet, label in bad_cases:
            bad_file.write_text(snippet, encoding="utf-8")
            try:
                _scan_sources(tmp_src, inventory)
            except AssertionError:
                pass
            else:
                raise AssertionError(f"Safety audit failed to reject {label}")


def _verify_credential_redaction() -> None:
    if str(ROOT / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "src"))

    bduss_sentinel = "BDUSS_SECRET_SENTINEL_999999"
    stoken_sentinel = "STOKEN_SECRET_SENTINEL_888888"

    from baidu_photo_manager.domain.parser import mask_secret, redact_secrets

    masked = mask_secret(bduss_sentinel)
    assert bduss_sentinel not in masked
    assert redact_secrets(f"BDUSS={bduss_sentinel}; STOKEN={stoken_sentinel}", [bduss_sentinel, stoken_sentinel]).find(bduss_sentinel) == -1

    # Also verify adapter/application redaction when present
    cred_store_file = SRC_PKG / "adapters" / "credential_store.py"
    if cred_store_file.is_file():
        from baidu_photo_manager.adapters.credential_store import LocalCredentialStore

        with tempfile.TemporaryDirectory(prefix="bpm-cred-") as td:
            store = LocalCredentialStore(pathlib.Path(td))
            store.save(bduss_sentinel, stoken_sentinel)
            status = json.dumps(store.get_masked_status(), ensure_ascii=False)
            assert bduss_sentinel not in status, "Raw BDUSS leaked in masked status"
            assert stoken_sentinel not in status, "Raw STOKEN leaked in masked status"


def main() -> int:
    inventory = json.loads((ROOT / "tests" / "safety-inventory.json").read_text(encoding="utf-8"))
    scan_info = _scan_sources(SRC_PKG, inventory)
    _negative_write_self_test(inventory)
    _verify_credential_redaction()

    result = {
        "passed": True,
        "readOnlyEndpointsVerified": True,
        "noWriteApiCalls": True,
        "credentialRedactionVerified": True,
        **scan_info,
    }
    ev_dir = os.environ.get("BPM_EVIDENCE_DIR")
    if ev_dir:
        out = pathlib.Path(ev_dir) / "safety-audit-results.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
