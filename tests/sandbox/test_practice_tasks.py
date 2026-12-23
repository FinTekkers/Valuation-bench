"""Metric 5: every analyst practice task with data files runs in the sandbox, through the same
entry points as a live run, and gets the same full grade as outside it.

No practice task stores a reference solution, so each runs a small script that reads every one
of its files (printing their sha256) and prints the known answer block. The answers are read on
the host and written into the script; the sandbox never sees answers/. Failure messages name
task ids and scores only, never answer values.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sandbox_helpers import ROOT

from valuation_bench import adapters, sandbox
from valuation_bench.cli import answers_for, load_dir, task_tracks, task_workdir
from valuation_bench.grade import grade

pytestmark = pytest.mark.sandbox

TASKS = ROOT / "tasks" / "dev-v0.2"  # the public practice set only, never a path from the env
ANALYST = {tid: t for tid, t in load_dir(TASKS).items() if "analyst" in task_tracks(t) and t.get("files")}

SCRIPT = """
import hashlib, json
for name in NAMES:
    with open(name, "rb") as f:
        print("sha256", name, hashlib.sha256(f.read()).hexdigest())
print("```json\\n" + json.dumps({"answers": ANSWERS}) + "\\n```")
"""


@pytest.fixture
def workdir(request):
    wd = task_workdir(TASKS, ANALYST[request.param])
    yield wd
    sandbox.clear_scratch(wd)
    shutil.rmtree(wd, ignore_errors=True)


def test_every_analyst_task_with_files_is_collected():
    assert len(ANALYST) == 24
    assert {p.name for p in (TASKS / "files").iterdir() if p.is_dir()} == set(ANALYST)


@pytest.mark.parametrize("workdir", sorted(ANALYST), indirect=True)
def test_practice_task_grade(workdir, default_venv, request):
    tid = request.node.callspec.params["workdir"]
    task = ANALYST[tid]
    record = answers_for({tid: task}, None, TASKS)[tid]
    names = [f["name"] for f in task["files"]]
    code = f"NAMES = {names!r}\nANSWERS = {json.dumps(record['answers'])}\n" + SCRIPT

    out = sandbox.run(code, cwd=workdir)

    seen = dict(line.split()[1:] for line in out.splitlines() if line.startswith("sha256 "))
    for name in names:
        want = hashlib.sha256((TASKS / "files" / tid / name).read_bytes()).hexdigest()
        if seen.get(name) != want:
            pytest.fail(f"{tid}: {name} was not read intact in the sandbox", pytrace=False)
    host_reply = "```json\n" + json.dumps({"answers": record["answers"]}) + "\n```"
    inside, outside = grade(record, out), grade(record, host_reply)
    if outside.score != 1.0:
        pytest.fail(f"{tid}: control grade is {outside.score}, not a full pass", pytrace=False)
    if (inside.score, inside.parsed, [o.correct for o in inside.outputs]) != (
            outside.score, outside.parsed, [o.correct for o in outside.outputs]):
        pytest.fail(f"{tid}: sandbox grade {inside.score} != host grade {outside.score}", pytrace=False)


def test_vbpy_reads_task_file(default_venv):
    tid = min(ANALYST)
    wd = task_workdir(TASKS, ANALYST[tid])
    try:
        name = ANALYST[tid]["files"][0]["name"]
        p = subprocess.run([str(adapters.VBPY), "-c", f"print(open({name!r}).read()[:20])"],
                           capture_output=True, text=True, timeout=120, check=False,
                           env={**os.environ, "VB_WORKDIR": wd})
        assert p.returncode == 0, p.stderr[-300:]
        # run() returns the code's own output line; vbpy prints it with one more newline.
        assert p.stdout == Path(wd, name).read_text()[:20] + "\n\n"
    finally:
        sandbox.clear_scratch(wd)
        shutil.rmtree(wd, ignore_errors=True)
