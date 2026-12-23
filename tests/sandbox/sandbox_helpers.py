"""Helpers shared by the sandbox tests."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from valuation_bench import sandbox

ROOT = Path(__file__).resolve().parents[2]


def sandbox_json(code: str, **kw) -> dict:
    """Run `code`, which prints one JSON object as its last line, and parse that line."""
    out = sandbox.run(code, **kw)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        pytest.fail(f"sandbox output was not JSON: {out[-500:]}", pytrace=False)


def host_pids(match) -> set[int]:
    """Host PIDs whose command line satisfies `match(argv)`."""
    pids = set()
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            argv = (p / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue
        if match(argv):
            pids.add(int(p.name))
    return pids
