"""Targeted and full acceptance gate runner modeled on xiaolai/checkmate.

Modes:
  --list         Show each gate status (current vs stale) without running anything
  --check-map    Verify all git-tracked files map to a gate or untested, and zero dead patterns
  --changed      Run only stale gates whose input files or gate definitions changed
  --only a,b     Run named gates in canonical order
  --full         Run every gate in order, verify no mid-run edits, and certify .evidence/acceptance.json
  --live-smoke   Run user-owned real-account read-only smoke test (exits 3 UNVERIFIED if creds missing)
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

if not __debug__:
    raise SystemExit("Gate runner requires assertions enabled: do not run python with -O.")

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from aggregate_evidence import aggregate  # noqa: E402
from gate_check import check_gate  # noqa: E402
from source_hashes import hash_tree  # noqa: E402

ROOT = SCRIPTS_DIR.parent
RUNNER_FILES = ("scripts/run_gates.py", "scripts/gate_check.py")
UNVERIFIED = 3


def load_map(root: pathlib.Path) -> dict:
    return json.loads((root / "scripts" / "gates.json").read_text(encoding="utf-8"))


def gate_definition_digest(root: pathlib.Path, gate: dict) -> str:
    h = hashlib.sha256()
    for rel in RUNNER_FILES:
        h.update((root / rel).read_bytes())
    h.update(json.dumps(gate, sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def matches_pattern(rel_path: str, pattern: str) -> bool:
    """Match relative POSIX path; trailing '/*' matches any nested descendant too."""
    if pattern.endswith("/*"):
        prefix = pattern[:-2]
        if rel_path == prefix or rel_path.startswith(prefix + "/"):
            return True
    return fnmatch.fnmatch(rel_path, pattern)


def unmapped_files(hashes: dict[str, str], map_cfg: dict) -> list[str]:
    patterns = list(map_cfg.get("shared", []))
    for g in map_cfg["gates"]:
        patterns.extend(g.get("inputs", []))
    untested = set(map_cfg.get("untested", {}).keys())
    missing: list[str] = []
    for path in sorted(hashes):
        if path in untested:
            continue
        if not any(matches_pattern(path, pat) for pat in patterns):
            missing.append(path)
    return missing


def dead_patterns(hashes: dict[str, str], map_cfg: dict) -> list[str]:
    all_patterns = list(map_cfg.get("shared", []))
    for g in map_cfg["gates"]:
        all_patterns.extend(g.get("inputs", []))
    dead: list[str] = []
    for pat in all_patterns:
        if not any(matches_pattern(path, pat) for path in hashes):
            dead.append(pat)
    return sorted(set(dead))


def gate_inputs(gate: dict, map_cfg: dict, hashes: dict[str, str]) -> dict[str, str]:
    patterns = list(map_cfg.get("shared", [])) + list(gate.get("inputs", []))
    return {
        path: digest
        for path, digest in sorted(hashes.items())
        if any(matches_pattern(path, pat) for pat in patterns)
    }


def ledger_path(root: pathlib.Path) -> pathlib.Path:
    override = os.environ.get("BPM_GATE_LEDGER")
    if override:
        return pathlib.Path(override).expanduser().resolve()
    repo_hash = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:12]
    local_app = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local_app) if local_app else pathlib.Path.home() / ".cache"
    return base / "baidu-photo-manager-gates" / f"{repo_hash}.json"


def load_ledger(root: pathlib.Path) -> dict:
    lp = ledger_path(root)
    if not lp.exists():
        return {}
    try:
        data = json.loads(lp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_ledger(root: pathlib.Path, changes: dict) -> None:
    lp = ledger_path(root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    current = load_ledger(root)
    current.update(changes)
    lp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")


def stale_reason(root: pathlib.Path, gate: dict, map_cfg: dict, hashes: dict[str, str], ledger: dict) -> str | None:
    name = gate["name"]
    entry = ledger.get(name)
    if not entry:
        return "never passed"
    if entry.get("definition") != gate_definition_digest(root, gate):
        return "gate definition changed"
    current_inputs = gate_inputs(gate, map_cfg, hashes)
    if entry.get("inputs") != current_inputs:
        old = entry.get("inputs", {})
        changed = sorted(k for k in (set(old) | set(current_inputs)) if old.get(k) != current_inputs.get(k))
        sample = ", ".join(changed[:3])
        return f"inputs changed ({sample})"
    return None


def evidence_dir_for_run(root: pathlib.Path, full: bool) -> pathlib.Path:
    env_dir = os.environ.get("BPM_EVIDENCE_DIR")
    if env_dir:
        p = pathlib.Path(env_dir).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    if full:
        p = (root / ".evidence").resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return pathlib.Path(tempfile.mkdtemp(prefix="bpm-evidence-")).resolve()


def run_single_gate(root: pathlib.Path, gate: dict, evidence_dir: pathlib.Path) -> None:
    """Run one gate inside a clean isolated TMPDIR and fail if any temp artifact leaks."""
    isolated_tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"bpm-tmp-{gate['name']}-")).resolve()
    try:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["BPM_EVIDENCE_DIR"] = str(evidence_dir)
        env["TMPDIR"] = str(isolated_tmp)
        env["TEMP"] = str(isolated_tmp)
        env["TMP"] = str(isolated_tmp)
        env.pop("PYTHONOPTIMIZE", None)

        cmd = list(gate["run"])
        if cmd and cmd[0] == "python":
            cmd[0] = sys.executable

        print(f"[gate:{gate['name']}] running: {' '.join(cmd)}", flush=True)
        proc = subprocess.run(cmd, cwd=str(root), env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"Gate '{gate['name']}' exited with code {proc.returncode}")

        check_gate(evidence_dir, gate)

        leftovers = sorted(str(p.relative_to(isolated_tmp)) for p in isolated_tmp.rglob("*"))
        if leftovers:
            raise RuntimeError(
                f"Gate '{gate['name']}' leaked temporary files in TMPDIR: {leftovers[:10]}"
            )
        print(f"[gate:{gate['name']}] PASSED", flush=True)
    finally:
        shutil.rmtree(isolated_tmp, ignore_errors=True)


def run_gates(root: pathlib.Path, gate_names: list[str], full: bool = False) -> int:
    map_cfg = load_map(root)
    gates_by_name = {g["name"]: g for g in map_cfg["gates"]}
    hashes = hash_tree(root)
    ev_dir = evidence_dir_for_run(root, full=full)

    if full:
        (ev_dir / "acceptance.json").unlink(missing_ok=True)
        (ev_dir / "source-hashes-start.json").write_text(
            json.dumps(hashes, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    changes: dict = {}
    for name in gate_names:
        gate = gates_by_name[name]
        try:
            run_single_gate(root, gate, ev_dir)
        except Exception as exc:
            print(f"[gate:{name}] FAILED: {exc}", file=sys.stderr, flush=True)
            return 1
        changes[name] = {
            "inputs": gate_inputs(gate, map_cfg, hashes),
            "definition": gate_definition_digest(root, gate),
            "passedAt": time.time(),
            "evidence": str(ev_dir),
            "full": full,
        }

    if full:
        summary = aggregate(ev_dir, root=root)
        print(f"[certify] acceptance.json written at {ev_dir / 'acceptance.json'}")
        print(json.dumps(summary, ensure_ascii=False, indent=2))

    save_ledger(root, changes)
    return 0


def default_live_creds_path() -> pathlib.Path:
    env_p = os.environ.get("BPM_LIVE_CREDS_FILE")
    if env_p:
        return pathlib.Path(env_p).expanduser().resolve()
    return pathlib.Path.home() / ".config" / "baidu-photo-manager" / "live-smoke-creds.json"


def run_live_smoke(root: pathlib.Path) -> int:
    creds_file = default_live_creds_path()
    if not creds_file.is_file():
        print(
            f"[live-smoke] UNVERIFIED: credentials file not found at {creds_file}.\n"
            "Create a JSON file with {\"bduss\": \"...\", \"stoken\": \"...\"} or set BPM_LIVE_CREDS_FILE.",
            file=sys.stderr,
        )
        return UNVERIFIED
    try:
        data = json.loads(creds_file.read_text(encoding="utf-8"))
        if not data.get("bduss") or not data.get("stoken"):
            print(f"[live-smoke] UNVERIFIED: missing bduss/stoken in {creds_file}.", file=sys.stderr)
            return UNVERIFIED
    except Exception as exc:
        print(f"[live-smoke] UNVERIFIED: unreadable credentials file {creds_file}: {exc}", file=sys.stderr)
        return UNVERIFIED

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["BPM_LIVE_CREDS_FILE"] = str(creds_file)
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "test_live_smoke.py")],
        cwd=str(root),
        env=env,
    )
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=pathlib.Path, default=ROOT, help="Repository root override")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--full", action="store_true")
    mode.add_argument("--changed", action="store_true")
    mode.add_argument("--only")
    mode.add_argument("--check-map", action="store_true")
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--live-smoke", action="store_true")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if args.live_smoke:
        return run_live_smoke(root)

    map_cfg = load_map(root)
    order = [g["name"] for g in map_cfg["gates"]]
    gates_by_name = {g["name"]: g for g in map_cfg["gates"]}
    hashes = hash_tree(root)

    missing = unmapped_files(hashes, map_cfg)
    if missing:
        print("Files that belong to no gate (add to scripts/gates.json or 'untested'):", file=sys.stderr)
        for p in missing:
            print(f"  {p}", file=sys.stderr)
        return 2

    dead = dead_patterns(hashes, map_cfg)
    if dead:
        print("Patterns in scripts/gates.json matching zero tracked files:", file=sys.stderr)
        for pat in dead:
            print(f"  {pat}", file=sys.stderr)
        return 2

    if args.check_map:
        print(f"Every one of {len(hashes)} tracked files is mapped, and zero dead patterns exist.")
        return 0

    ledger = load_ledger(root)
    if args.list:
        for name in order:
            reason = stale_reason(root, gates_by_name[name], map_cfg, hashes, ledger)
            status = "current" if reason is None else f"RUN: {reason}"
            print(f"{name:16} {status}")
        return 0

    if args.full:
        return run_gates(root, order, full=True)

    if args.only is not None:
        requested = [n.strip() for n in args.only.split(",") if n.strip()]
        unknown = [n for n in requested if n not in gates_by_name]
        if not requested or unknown:
            print(f"Unknown gate(s): {unknown}. Valid gates: {', '.join(order)}", file=sys.stderr)
            return 2
        selected = [n for n in order if n in requested]
        return run_gates(root, selected, full=False)

    # --changed
    selected = [
        name for name in order
        if stale_reason(root, gates_by_name[name], map_cfg, hashes, ledger) is not None
    ]
    if not selected:
        print("Every gate already passed on the current inputs; nothing to run.")
        return 0
    return run_gates(root, selected, full=False)


if __name__ == "__main__":
    sys.exit(main())
