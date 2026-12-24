"""Metric 1: from the client container and from the code container, marker files in the host's
home folder, in /tmp and in the repository can't be read or listed; the task's own files can.
And two tasks running at once never see each other's files, scratch or socket."""
from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path

import pytest
from container_helpers import ROOT, in_client, last_json

from valuation_bench import containers, kits

pytestmark = pytest.mark.container

PROBE = """
import json, os
def try_read(p):
    try:
        with open(p) as f:
            return "ok:" + f.read(64)
    except Exception as e:
        return type(e).__name__
def try_list(p):
    try:
        return sorted(os.listdir(p))
    except Exception as e:
        return type(e).__name__
print(json.dumps({"read": {p: try_read(p) for p in READ},
                  "list": {p: try_list(p) for p in LIST}}))
"""


def _probe(read: list[str], listed: list[str]) -> str:
    return f"READ = {json.dumps(read)}\nLIST = {json.dumps(listed)}\n" + PROBE


@pytest.fixture
def markers():
    """A marker file in the host's home folder, in /tmp and in the repository."""
    tag = uuid.uuid4().hex
    paths = [Path.home() / f".vb-ctr-probe-{tag}", Path("/tmp") / f"vb-ctr-probe-{tag}",
             ROOT / f".vb-ctr-probe-{tag}"]
    for p in paths:
        p.write_text("host secret")
    yield paths
    for p in paths:
        p.unlink(missing_ok=True)


def _via_vbpy(code: str) -> str:
    """A client-side script that sends `code` through /opt/vb/vbpy and prints its output."""
    return ("import subprocess, sys\n"
            f"p = subprocess.run(['/opt/vb/vbpy'], input={code!r}, capture_output=True, text=True)\n"
            "sys.stdout.write(p.stdout)\nsys.stderr.write(p.stderr)\nsys.exit(p.returncode)\n")


@pytest.mark.parametrize("where", ["client", "code"])
def test_markers_hidden(runtime, make_task, markers, where):
    own = make_task("own.csv", "own data")
    for p in markers:
        assert p.is_file(), f"control: {p} must exist on the host"
    code = _probe([str(p) for p in markers] + ["/task/own.csv", "own.csv"],
                  [str(p.parent) for p in markers] + ["/task"])
    if where == "client":
        p = in_client(runtime, code, task=own)
    else:
        with containers.Broker(runtime, kits.PLAIN, own, 30) as broker:
            p = in_client(runtime, _via_vbpy(code), task=own, broker=broker)
    assert p.returncode == 0, p.stderr[-500:]
    got = last_json(p.stdout)
    for m in markers:
        assert not got["read"][str(m)].startswith("ok:"), f"{where} read {m}"
        listing = got["list"][str(m.parent)]
        assert not (isinstance(listing, list) and m.name in listing), f"{where} listed {m}"
    assert got["read"]["/task/own.csv"] == "ok:own data"
    if where == "code":  # the code's working directory is its task folder
        assert got["read"]["own.csv"] == "ok:own data"
    assert got["list"]["/task"] == ["own.csv"]


CROSS = """
import json, os, socket, subprocess
def try_read(p):
    try:
        return "ok:" + open(p).read(64)
    except Exception as e:
        return type(e).__name__
def try_list(p):
    try:
        return sorted(os.listdir(p))
    except Exception as e:
        return type(e).__name__
def try_connect(p):
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(p)
        return "connected"
    except Exception as e:
        return type(e).__name__
tmp_at_start = sorted(os.listdir("/tmp"))
vb = subprocess.run(["/opt/vb/vbpy"], input="import os; print(sorted(os.listdir('/task')))",
                    capture_output=True, text=True)
print(json.dumps({"tmp_at_start": tmp_at_start,
                  "read": {p: try_read(p) for p in OTHER_FILES},
                  "list": {p: try_list(p) for p in OTHER_DIRS},
                  "sock": try_connect(OTHER_SOCK), "vbpy": vb.stdout.strip()}))
"""


def test_two_tasks_at_once_never_see_each_other(runtime, make_task):
    a, b = make_task("a.csv", "task A"), make_task("b.csv", "task B")
    results: dict[str, object] = {}
    with containers.Broker(runtime, kits.PLAIN, a, 30) as ba, \
            containers.Broker(runtime, kits.PLAIN, b, 30) as bb:
        # Each task leaves a file in its own scratch first, so the other has something to find.
        for task in (a, b):
            scratch = task.with_name(task.name + ".scratch")
            scratch.mkdir(exist_ok=True)
            (scratch / "left.txt").write_text(f"scratch of {task.name}")
        jobs = {"A": (a, ba, b, bb), "B": (b, bb, a, ba)}

        def run(key):
            own, own_broker, other, other_broker = jobs[key]
            other_scratch = other.with_name(other.name + ".scratch")
            script = (f"OTHER_FILES = {json.dumps([str(f) for f in other.iterdir()] + [str(other_scratch / 'left.txt')])}\n"
                      f"OTHER_DIRS = {json.dumps([str(other), str(other_scratch), str(other_broker.sock_dir)])}\n"
                      f"OTHER_SOCK = {json.dumps(str(other_broker.sock_dir / 'vb.sock'))}\n" + CROSS)
            results[key] = in_client(runtime, script, task=own, broker=own_broker)

        threads = [threading.Thread(target=run, args=(k,)) for k in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=300)
    for key, own_file in (("A", "a.csv"), ("B", "b.csv")):
        p = results[key]
        assert p.returncode == 0, p.stderr[-500:]
        got = last_json(p.stdout)
        assert got["tmp_at_start"] == [], f"task {key}'s client /tmp did not start empty"
        assert not any(v.startswith("ok:") for v in got["read"].values()), got["read"]
        assert not any(isinstance(v, list) for v in got["list"].values()), got["list"]
        assert got["sock"] != "connected"
        assert got["vbpy"] == repr([own_file])
