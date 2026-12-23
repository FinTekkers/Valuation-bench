"""Guardrail 2: the 60-second sandbox limit, the 12-call limit and the 900-second CLI limit stay."""
from __future__ import annotations

import inspect
import os
import time

import pytest
from sandbox_helpers import host_pids

from valuation_bench import adapters, sandbox

SPIN = """
import subprocess
subprocess.Popen(["/usr/bin/sleep", "TOKEN"])
while True:
    pass
"""


def _launchers() -> set[int]:
    return host_pids(lambda argv: "unshare" in argv[0] and str(sandbox.INIT) in argv)


def test_limit_constants_unchanged():
    assert adapters.MAX_TOOL_TURNS == 12
    assert inspect.signature(sandbox.run).parameters["timeout"].default == 60
    assert inspect.signature(adapters.run).parameters["timeout"].default == 900


@pytest.mark.sandbox
def test_timeout_kept(venv):
    token = f"1000.{os.getpid()}{time.time_ns() % 1000}"
    before = _launchers()
    t0 = time.monotonic()
    out = sandbox.run(SPIN.replace("TOKEN", token), timeout=2, venv=venv)
    elapsed = time.monotonic() - t0

    assert out == "(timed out after 2s)"
    assert elapsed < 2 + 3
    deadline = time.monotonic() + 3
    while (host_pids(lambda argv: token in argv) or _launchers() - before) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not host_pids(lambda argv: token in argv), "the task's child outlived the timeout"
    assert not _launchers() - before, "an unshare launcher outlived the timeout"
