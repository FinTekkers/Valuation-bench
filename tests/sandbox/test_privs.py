"""Metric 4: task code cannot gain privileges."""
from __future__ import annotations

import pytest
from sandbox_helpers import sandbox_json

pytestmark = pytest.mark.sandbox

PROBE = """
import json, os, subprocess
out = {"self": open("/proc/self/status").read(),
       "child": subprocess.run(["/usr/bin/cat", "/proc/self/status"], capture_output=True,
                               text=True).stdout,
       "sudo_exists": os.path.exists("/usr/bin/sudo")}
try:
    out["sudo_rc"] = subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode
except FileNotFoundError:
    out["sudo_rc"] = "missing"
print(json.dumps(out))
"""


def test_no_privs(venv):
    got = sandbox_json(PROBE, venv=venv)
    for which in ("self", "child"):
        assert "NoNewPrivs:\t1\n" in got[which], which
        assert "CapEff:\t0000000000000000\n" in got[which], which
    assert got["sudo_exists"]
    assert isinstance(got["sudo_rc"], int) and got["sudo_rc"] != 0
