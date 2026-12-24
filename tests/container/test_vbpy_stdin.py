"""Metric 3: the Python tool takes code on standard input only. Both `vbpy`s (the client
container's /opt/vb/vbpy and the host's scripts/vbpy) refuse a file path and `-c`."""
from __future__ import annotations

import subprocess

import pytest
from container_helpers import ROOT, in_client

from valuation_bench import containers, kits

SHIMS = {"container": ROOT / "container" / "vbpy", "host": ROOT / "scripts" / "vbpy"}
REFUSED = "vbpy: code must come on standard input"


@pytest.mark.parametrize("shim", list(SHIMS))
@pytest.mark.parametrize("args", [["-c", "print('ran')"], ["FILE"], ["-"], ["--", "FILE"]],
                         ids=["-c", "file", "dash", "double-dash"])
def test_refuses_arguments(tmp_path, shim, args):
    f = tmp_path / "code.py"
    f.write_text("print('ran')\n")
    argv = [str(SHIMS[shim]), *[str(f) if a == "FILE" else a for a in args]]
    p = subprocess.run(argv, input="print('stdin ran')", capture_output=True, text=True,
                       timeout=60, check=False)
    assert p.returncode == 2
    assert p.stderr.strip() == REFUSED
    assert "ran" not in p.stdout


@pytest.mark.container
def test_runs_code_on_stdin(runtime, make_task):
    task = make_task("own.csv", "own data")
    with containers.Broker(runtime, kits.PLAIN, task, 30) as broker:
        p = in_client(runtime, "print(open('own.csv').read(), 6 * 7)", task=task, broker=broker,
                      argv=[containers.VBPY])
    assert p.returncode == 0, p.stderr[-500:]
    assert p.stdout == "own data 42\n\n"
