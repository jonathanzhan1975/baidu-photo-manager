"""Shared result checks used by run_gates.py and aggregate_evidence.py."""
from __future__ import annotations

import json
import pathlib
import re

if not __debug__:
    raise SystemExit("Acceptance checks require assertions enabled: do not run python with -O or PYTHONOPTIMIZE.")

OPTIONAL_SKIPS: set[str] = set()


def check_result(evidence: pathlib.Path, file: str, requires: tuple[str, ...] = ()) -> dict:
    """Validate a gate JSON evidence file: passed=True, all requires=True, no unexpected False or failed*."""
    target = evidence / file
    assert target.exists(), f"Missing gate result file: {target}"
    value = json.loads(target.read_text(encoding="utf-8"))
    assert isinstance(value, dict), f"{file}: result must be a JSON object"
    assert value.get("passed") is True, f"{file}: passed is not True ({value.get('passed')!r})"
    missing = [key for key in requires if value.get(key) is not True]
    assert not missing, f"{file}: required checks missing or not True: {missing}"
    bad = [
        k
        for k, v in value.items()
        if v is False or (isinstance(v, str) and v.startswith("failed"))
    ]
    assert not bad, f"{file}: failed sub-results: {bad}"
    return value


def check_unit(evidence: pathlib.Path) -> dict:
    """Validate pytest-unit.log and unit-results.json with zero unexpected skipped tests."""
    log_path = evidence / "pytest-unit.log"
    assert log_path.exists(), f"Missing unit test log: {log_path}"
    log = log_path.read_text(encoding="utf-8", errors="replace")
    assert "FAILED" not in log and "ERROR" not in log, "Unit test log contains FAILED or ERROR"
    skipped_matches = re.findall(r"^SKIPPED\s+\[\d+\]\s+(.+)$", log, flags=re.M)
    # Also check verbose lines like "tests/unit/test_domain.py::test_x SKIPPED"
    skipped_verbose = re.findall(r"^([^\s]+::[^\s]+)\s+SKIPPED", log, flags=re.M)
    all_skipped = set(skipped_matches) | set(skipped_verbose)
    unexpected = all_skipped - OPTIONAL_SKIPS
    assert not unexpected, f"Unexpected skipped unit tests: {sorted(unexpected)}"
    res = check_result(
        evidence,
        "unit-results.json",
        ("zeroUnexpectedSkips", "fixturesVerified", "dedupRulesVerified", "mediaClassifierVerified"),
    )
    return res


def check_gate(evidence: pathlib.Path, gate: dict) -> dict:
    """Dispatch gate evidence validation."""
    if gate["name"] == "unit":
        return check_unit(evidence)
    return check_result(evidence, gate["result"], tuple(gate.get("requires", ())))
