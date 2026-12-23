"""Metric 3: the sandbox has its own process view and its own /proc."""
from __future__ import annotations

import os
import subprocess
import time

import pytest
from sandbox_helpers import host_pids, sandbox_json

pytestmark = pytest.mark.sandbox

PROBE = """
import json, os
procs = {}
for name in os.listdir("/proc"):
    if name.isdigit():
        try:
            procs[name] = open(f"/proc/{name}/cmdline", "rb").read().decode(errors="replace")
        except OSError:
            procs[name] = ""
print(json.dumps({"self": os.getpid(), "procs": procs}))
"""


def test_own_proc(venv):
    token = f"37.{os.getpid()}{time.time_ns() % 1000}"
    sleeper = subprocess.Popen(["sleep", token])
    try:
        # Control: the host sees the sleeper.
        assert sleeper.pid in host_pids(lambda argv: token in argv)
        got = sandbox_json(PROBE, venv=venv)
    finally:
        sleeper.kill()
        sleeper.wait()
    pids = {int(p) for p in got["procs"]}
    assert not any(token in cmd for cmd in got["procs"].values())
    assert got["self"] in pids and 1 in pids
    assert len(pids) <= 3, got["procs"]  # `timeout` as PID 1, the task's Python, nothing else
