"""SHA-256 hashing of git-tracked repository files for gate staleness and mid-run mutation checks."""
from __future__ import annotations

import hashlib
import pathlib
import subprocess


def tracked_files(root: pathlib.Path) -> list[str]:
    """Return sorted relative POSIX paths of all existing git-tracked files."""
    res = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(root),
        capture_output=True,
        check=True,
    )
    raw = res.stdout.decode("utf-8", errors="replace")
    paths = [p for p in raw.split("\0") if p and (root / p).is_file()]
    return sorted(paths)


def hash_tree(root: pathlib.Path) -> dict[str, str]:
    """Compute SHA-256 hex digest for every existing git-tracked file."""
    root = pathlib.Path(root).resolve()
    result: dict[str, str] = {}
    for rel in tracked_files(root):
        h = hashlib.sha256()
        h.update((root / rel).read_bytes())
        result[rel] = h.hexdigest()
    return result


def differs(start_hashes: dict[str, str], root: pathlib.Path) -> list[str]:
    """Return sorted list of tracked paths added, deleted, or modified since start_hashes."""
    current = hash_tree(pathlib.Path(root))
    all_keys = set(start_hashes) | set(current)
    return sorted(k for k in all_keys if start_hashes.get(k) != current.get(k))
