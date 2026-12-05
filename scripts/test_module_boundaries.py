"""Enforce strict 4-layer dependency boundaries with negative self-tests."""
from __future__ import annotations

import ast
import json
import os
import pathlib
import shutil
import sys
import tempfile

if not __debug__:
    raise SystemExit("Architecture gate requires Python assertions enabled.")

FORBIDDEN_DOMAIN_MODULES = {
    "sqlite3",
    "httpx",
    "requests",
    "fastapi",
    "starlette",
    "uvicorn",
    "pydantic",
    "urllib",
    "http",
    "socket",
    "subprocess",
    "aiohttp",
}

FORBIDDEN_APP_MODULES = {
    "sqlite3",
    "httpx",
    "requests",
    "fastapi",
    "starlette",
    "uvicorn",
    "aiohttp",
}

FORBIDDEN_ROUTE_MODULES = {"sqlite3", "httpx", "requests", "aiohttp"}

PKG = "baidu_photo_manager"


def extract_imports(py_file: pathlib.Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                modules.add(node.module)
            elif node.level > 0 and node.module:
                modules.add(f"RELATIVE:{node.level}:{node.module}")
            elif node.level > 0:
                modules.add(f"RELATIVE:{node.level}")
    return modules


def _layer_of(rel_parts: tuple[str, ...]) -> str | None:
    if len(rel_parts) >= 2 and rel_parts[0] in {"domain", "application", "adapters", "web"}:
        return rel_parts[0]
    return None


def _internal_target_layer(mod: str, current_layer: str | None) -> str | None:
    if mod.startswith(f"{PKG}."):
        rest = mod[len(PKG) + 1 :]
        head = rest.split(".")[0]
        if head in {"domain", "application", "adapters", "web"}:
            return head
    if mod.startswith("RELATIVE:"):
        parts = mod.split(":")
        level = int(parts[1])
        sub = parts[2] if len(parts) > 2 else ""
        if level == 1 and current_layer:
            return current_layer
        if level >= 2 and sub:
            head = sub.split(".")[0]
            if head in {"domain", "application", "adapters", "web"}:
                return head
    return None


def check_boundaries(root: pathlib.Path) -> dict:
    src_pkg = root / "src" / PKG
    assert src_pkg.is_dir(), f"Missing package directory: {src_pkg}"

    py_files = sorted(src_pkg.rglob("*.py"))
    assert py_files, f"No Python source files under {src_pkg}"

    checked_count = 0
    for py_file in py_files:
        rel = py_file.relative_to(src_pkg)
        layer = _layer_of(rel.parts)
        if layer is None:
            continue
        checked_count += 1
        imports = extract_imports(py_file)
        top_names = {m.split(".")[0] for m in imports if not m.startswith("RELATIVE:")}

        if layer == "domain":
            bad_io = top_names & FORBIDDEN_DOMAIN_MODULES
            assert not bad_io, f"{rel}: domain layer cannot import IO/framework modules {sorted(bad_io)}"
            for mod in imports:
                target = _internal_target_layer(mod, layer)
                if target is not None:
                    assert target == "domain", f"{rel}: domain cannot depend on {target} ({mod})"

        elif layer == "application":
            bad_app = top_names & FORBIDDEN_APP_MODULES
            assert not bad_app, f"{rel}: application layer cannot import IO/web modules {sorted(bad_app)}"
            for mod in imports:
                target = _internal_target_layer(mod, layer)
                if target is not None:
                    assert target in {"domain", "application"}, (
                        f"{rel}: application cannot depend on {target} ({mod})"
                    )

        elif layer == "adapters":
            for mod in imports:
                target = _internal_target_layer(mod, layer)
                if target is not None:
                    assert target in {"domain", "adapters"}, (
                        f"{rel}: adapters cannot depend on {target} ({mod})"
                    )

        elif layer == "web":
            is_composition_root = rel.name in {"app.py", "__init__.py"}
            for mod in imports:
                target = _internal_target_layer(mod, layer)
                if target == "adapters" and not is_composition_root:
                    raise AssertionError(f"{rel}: only web/app.py may import adapters ({mod})")
            if rel.name == "routes.py":
                bad_route = top_names & FORBIDDEN_ROUTE_MODULES
                assert not bad_route, f"{rel}: web/routes.py cannot import {sorted(bad_route)}"

    return {"checkedFiles": checked_count}


def _rejects(tmp_root: pathlib.Path, rel_target: str, bad_line: str, label: str) -> None:
    target = tmp_root / rel_target
    target.parent.mkdir(parents=True, exist_ok=True)
    original = target.read_text(encoding="utf-8") if target.exists() else None
    new_text = (original + "\n" + bad_line + "\n") if original is not None else (bad_line + "\n")
    target.write_text(new_text, encoding="utf-8")
    try:
        check_boundaries(tmp_root)
    except AssertionError:
        return
    finally:
        if original is None:
            target.unlink(missing_ok=True)
        else:
            target.write_text(original, encoding="utf-8")
    raise AssertionError(f"Negative boundary self-test failed to reject: {label}")


def test_rejections(root: pathlib.Path) -> int:
    with tempfile.TemporaryDirectory(prefix="bpm-arch-") as td:
        tmp_root = pathlib.Path(td)
        shutil.copytree(root / "src", tmp_root / "src")
        # Ensure representative layer files exist even during early scaffold steps
        for sub in ("domain", "application", "adapters", "web"):
            (tmp_root / "src" / PKG / sub).mkdir(parents=True, exist_ok=True)

        cases = [
            ("src/baidu_photo_manager/domain/_neg_test.py", "import sqlite3", "domain imports sqlite3"),
            ("src/baidu_photo_manager/domain/_neg_test.py", "import httpx", "domain imports httpx"),
            (
                "src/baidu_photo_manager/application/_neg_test.py",
                "from baidu_photo_manager.adapters.baidu_cookie import BaiduCookieClient",
                "application imports adapters",
            ),
            ("src/baidu_photo_manager/web/routes.py", "import httpx", "routes.py imports httpx"),
            (
                "src/baidu_photo_manager/adapters/_neg_test.py",
                "from baidu_photo_manager.web import app",
                "adapters imports web",
            ),
        ]
        for rel_path, code_line, label in cases:
            _rejects(tmp_root, rel_path, code_line, label)
        return len(cases)


def main() -> int:
    root = pathlib.Path(__file__).resolve().parent.parent
    stats = check_boundaries(root)
    neg_count = test_rejections(root)
    result = {
        "passed": True,
        "dependencyDirection": True,
        "domainZeroIO": True,
        "negativeSelfTestPassed": True,
        "negativeCases": neg_count,
        **stats,
    }
    ev_dir = os.environ.get("BPM_EVIDENCE_DIR")
    if ev_dir:
        out = pathlib.Path(ev_dir) / "architecture-results.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
