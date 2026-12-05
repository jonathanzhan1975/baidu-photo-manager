"""Gate 6 (gate-self-test): verify map coverage, incremental --changed, mid-run mutation, and TMPDIR leak checks."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile

if not __debug__:
    raise SystemExit("Gate self-test requires Python assertions enabled.")

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _force_rmtree(path: pathlib.Path) -> None:
    def _on_err(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_on_err)


def _run_py(args: list[str], cwd: pathlib.Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    merged = os.environ.copy()
    merged["PYTHONUTF8"] = "1"
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(cwd),
        env=merged,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _setup_mini_repo(repo: pathlib.Path) -> pathlib.Path:
    (repo / "scripts").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    for name in ("run_gates.py", "gate_check.py", "source_hashes.py", "aggregate_evidence.py"):
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)

    (repo / "src" / "a.py").write_text("VAL = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("VAL = 2\n", encoding="utf-8")

    (repo / "scripts" / "g1.py").write_text(
        "import json, os, pathlib\n"
        "ev = pathlib.Path(os.environ['BPM_EVIDENCE_DIR'])\n"
        "(ev / 'g1.json').write_text(json.dumps({'passed': True, 'ok': True}))\n"
        "open(ev / 'calls.log', 'a').write('g1\\n')\n",
        encoding="utf-8",
    )
    (repo / "scripts" / "g2.py").write_text(
        "import json, os, pathlib\n"
        "ev = pathlib.Path(os.environ['BPM_EVIDENCE_DIR'])\n"
        "(ev / 'g2.json').write_text(json.dumps({'passed': True, 'ok': True}))\n"
        "open(ev / 'calls.log', 'a').write('g2\\n')\n",
        encoding="utf-8",
    )
    (repo / "scripts" / "gates.json").write_text(
        json.dumps(
            {
                "shared": ["scripts/run_gates.py", "scripts/gate_check.py", "scripts/source_hashes.py"],
                "gates": [
                    {
                        "name": "g1",
                        "run": ["python", "scripts/g1.py"],
                        "result": "g1.json",
                        "requires": ["ok"],
                        "inputs": ["scripts/g1.py", "src/a.py"],
                    },
                    {
                        "name": "g2",
                        "run": ["python", "scripts/g2.py"],
                        "result": "g2.json",
                        "requires": ["ok"],
                        "inputs": ["scripts/g2.py", "src/b.py"],
                    },
                ],
                "untested": {
                    "scripts/gates.json": "gate config",
                    "scripts/aggregate_evidence.py": "aggregator",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    return repo


def test_real_repo_map() -> None:
    proc = _run_py([str(ROOT / "scripts" / "run_gates.py"), "--check-map"], cwd=ROOT)
    assert proc.returncode == 0, f"Real repo --check-map failed:\n{proc.stdout}\n{proc.stderr}"


def test_mini_repo_behaviors() -> None:
    td = pathlib.Path(tempfile.mkdtemp(prefix="bpm-gselt-"))
    try:
        repo = _setup_mini_repo(td / "repo")
        ev_dir = td / "ev"
        ledger_file = td / "ledger.json"
        env = {"BPM_EVIDENCE_DIR": str(ev_dir), "BPM_GATE_LEDGER": str(ledger_file)}

        # 1. --changed runs both g1 and g2 on first run
        p1 = _run_py(["scripts/run_gates.py", "--changed"], cwd=repo, env=env)
        assert p1.returncode == 0, p1.stderr
        calls = (ev_dir / "calls.log").read_text(encoding="utf-8").splitlines()
        assert calls == ["g1", "g2"], f"Expected ['g1', 'g2'], got {calls}"

        # 2. Second --changed runs nothing
        (ev_dir / "calls.log").write_text("", encoding="utf-8")
        p2 = _run_py(["scripts/run_gates.py", "--changed"], cwd=repo, env=env)
        assert p2.returncode == 0, p2.stderr
        assert (ev_dir / "calls.log").read_text(encoding="utf-8") == ""

        # 3. Modify src/b.py -> only g2 runs
        (repo / "src" / "b.py").write_text("VAL = 99\n", encoding="utf-8")
        p3 = _run_py(["scripts/run_gates.py", "--changed"], cwd=repo, env=env)
        assert p3.returncode == 0, p3.stderr
        calls3 = (ev_dir / "calls.log").read_text(encoding="utf-8").splitlines()
        assert calls3 == ["g2"], f"Expected only ['g2'], got {calls3}"

        # 4. Unmapped tracked file rejected with exit 2
        (repo / "src" / "unmapped.py").write_text("X = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/unmapped.py"], cwd=str(repo), check=True, capture_output=True)
        p_unmapped = _run_py(["scripts/run_gates.py", "--check-map"], cwd=repo, env=env)
        assert p_unmapped.returncode == 2, f"Expected exit 2 for unmapped file, got {p_unmapped.returncode}"
        subprocess.run(["git", "rm", "-f", "src/unmapped.py"], cwd=str(repo), check=True, capture_output=True)

        # 5. Mid-run mutation rejected by aggregate_evidence.py
        p_full = _run_py(["scripts/run_gates.py", "--full"], cwd=repo, env=env)
        assert p_full.returncode == 0, p_full.stderr
        assert (ev_dir / "acceptance.json").is_file()
        (repo / "src" / "a.py").write_text("VAL = 777\n", encoding="utf-8")
        p_agg = _run_py(["scripts/aggregate_evidence.py", str(ev_dir), str(repo)], cwd=repo, env=env)
        assert p_agg.returncode != 0, "Expected aggregate_evidence.py to reject mid-run source mutation"
        (repo / "src" / "a.py").write_text("VAL = 1\n", encoding="utf-8")

        # 6. TMPDIR leak detected and fails gate
        (repo / "scripts" / "g1.py").write_text(
            "import json, os, pathlib\n"
            "ev = pathlib.Path(os.environ['BPM_EVIDENCE_DIR'])\n"
            "tmp = pathlib.Path(os.environ['TMPDIR'])\n"
            "(tmp / 'leaked.txt').write_text('oops')\n"
            "(ev / 'g1.json').write_text(json.dumps({'passed': True, 'ok': True}))\n",
            encoding="utf-8",
        )
        p_leak = _run_py(["scripts/run_gates.py", "--only", "g1"], cwd=repo, env=env)
        assert p_leak.returncode != 0, "Expected TMPDIR leak to fail gate"
        assert "leaked temporary files" in p_leak.stderr
    finally:
        _force_rmtree(td)


def main() -> int:
    test_real_repo_map()
    test_mini_repo_behaviors()

    result = {
        "passed": True,
        "mapCoverageComplete": True,
        "incrementalSelectionCorrect": True,
        "midRunMutationRejected": True,
        "tmpLeakDetected": True,
    }
    ev_dir = os.environ.get("BPM_EVIDENCE_DIR")
    if ev_dir:
        out = pathlib.Path(ev_dir) / "gate-self-test-results.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
