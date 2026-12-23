"""A task_set fingerprint: which tasks a run scored, without saying what they are.

Two runs scored on exactly the same tasks of the same test-set version get the same value,
whatever kit, model or reasoning level produced them, so the leaderboard can pair their rows.
"""
from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable
from pathlib import Path

KEY_FILE = "set.key"
VERSION_FILE = "set.version"
KEY_BYTES = 32


def task_set(tasks_dir: Path, ids: Iterable[str]) -> str | None:
    """HMAC-SHA256 hex over the set version and the sorted scored ids, under tasks_dir/set.key.

    None if set.key or set.version is missing. The key never leaves this function.
    """
    key_path, version_path = tasks_dir / KEY_FILE, tasks_dir / VERSION_FILE
    if not key_path.is_file() or not version_path.is_file():
        return None
    key = key_path.read_bytes()
    if len(key) != KEY_BYTES:
        raise ValueError(f"{key_path} must be {KEY_BYTES} bytes, found {len(key)}")
    version = version_path.read_text().strip()
    msg = "\n".join([version, *sorted(set(ids))]).encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()
