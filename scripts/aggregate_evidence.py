"""Aggregate all gate results into acceptance.json after verifying zero mid-run source mutations."""
from __future__ import annotations

import json
import pathlib
import sys

if not __debug__:
    raise SystemExit("Acceptance checks require assertions enabled: do not run python with -O.")

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from gate_check import check_gate  # noqa: E402
from source_hashes import differs  # noqa: E402


def aggregate(evidence_dir: pathlib.Path, root: pathlib.Path | None = None) -> dict:
    """Validate all gates in scripts/gates.json and write acceptance.json."""
    root = (root or SCRIPTS_DIR.parent).resolve()
    gates_cfg = json.loads((root / "scripts" / "gates.json").read_text(encoding="utf-8"))
    gates = gates_cfg["gates"]

    summary: dict = {"liveSmoke": "deferred-user-owned", "gates": {}}
    for gate in gates:
        res = check_gate(evidence_dir, gate)
        summary["gates"][gate["name"]] = res

    start_file = evidence_dir / "source-hashes-start.json"
    assert start_file.exists(), f"Missing {start_file}"
    start_hashes = json.loads(start_file.read_text(encoding="utf-8"))
    changed = differs(start_hashes, root)
    assert not changed, f"Sources changed during the acceptance run: {changed[:20]}"

    summary["sourceHashes"] = start_hashes
    summary["certified"] = True
    (evidence_dir / "acceptance.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {k: v for k, v in summary.items() if k != "sourceHashes"}


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python scripts/aggregate_evidence.py <evidence_dir> [repo_root]", file=sys.stderr)
        return 2
    evidence_dir = pathlib.Path(sys.argv[1]).resolve()
    root = pathlib.Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else None
    result = aggregate(evidence_dir, root=root)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
