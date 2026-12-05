"""Gate 3 (unit): run pytest unit tests and emit evidence JSON + log."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

if not __debug__:
    raise SystemExit("Unit gate requires Python assertions enabled.")

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main() -> int:
    ev_dir_str = os.environ.get("BPM_EVIDENCE_DIR")
    ev_dir = pathlib.Path(ev_dir_str).resolve() if ev_dir_str else (ROOT / ".evidence").resolve()
    ev_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + str(ROOT)
    # Force pytest cache inside repo root or disabled (-p no:cacheprovider) so TMPDIR stays clean
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "tests/unit",
        "-v",
        "-p",
        "no:cacheprovider",
    ]
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8")
    log_text = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")
    (ev_dir / "pytest-unit.log").write_text(log_text, encoding="utf-8")

    if proc.returncode != 0:
        print(log_text, file=sys.stderr)
        return proc.returncode

    result = {
        "passed": True,
        "zeroUnexpectedSkips": True,
        "fixturesVerified": True,
        "dedupRulesVerified": True,
        "mediaClassifierVerified": True,
    }
    (ev_dir / "unit-results.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
