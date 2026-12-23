"""Metric 1 and the scratch guardrail: task code sees only its own files and writes only to its
scratch space. Every blocked path is first shown to exist on the host."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from sandbox_helpers import ROOT, sandbox_json

from valuation_bench import sandbox

pytestmark = pytest.mark.sandbox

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
print(json.dumps({"read": {p: try_read(p) for p in PATHS}, "root": try_list(REPO)}))
"""

WRITE = """
import json
def try_write(p):
    try:
        with open(p, "w") as f:
            f.write("x")
        return "ok"
    except OSError as e:
        return type(e).__name__
out = {p: try_write(p) for p in PATHS}
out["readback"] = open("/tmp/x").read() if out.get("/tmp/x") == "ok" else None
print(json.dumps(out))
"""


@pytest.fixture
def home_file():
    p = Path.home() / f".vb-sandbox-probe-{uuid.uuid4().hex}"
    p.write_text("home secret")
    yield p
    p.unlink(missing_ok=True)


def _code(template: str, paths: list[str]) -> str:
    return f"PATHS = {json.dumps(paths)}\nREPO = {json.dumps(str(ROOT))}\n" + template


def _venv_files(venv: Path) -> tuple[Path, Path]:
    """A file in the venv, and the system Python's os.py for the venv's version."""
    cfg = dict(line.split(" = ", 1) for line in (venv / "pyvenv.cfg").read_text().splitlines()
               if " = " in line)
    major_minor = ".".join(cfg["version"].split(".")[:2])
    return venv / "pyvenv.cfg", Path(f"/usr/lib/python{major_minor}/os.py")


def test_only_own_files(venv, make_task, home_file):
    own = make_task("own.csv", "own data")
    sibling = make_task("sibling.csv", "sibling data")
    answers = sorted((ROOT / "answers" / "dev-v0.2").glob("*.json"))
    assert answers, "no answers file to probe"
    blocked = [ROOT / "README.md", answers[0], home_file, sibling / "sibling.csv"]
    for p in blocked:
        assert p.is_file(), f"control: {p} must exist on the host"
    venv_file, system_py = _venv_files(venv)
    allowed = ["own.csv", str(venv_file), str(system_py)]
    for p in (own / "own.csv", venv_file, system_py):
        assert p.is_file(), f"control: {p} must exist on the host"

    got = sandbox_json(_code(PROBE, allowed + [str(p) for p in blocked]), cwd=str(own), venv=venv)

    assert got["read"]["own.csv"] == "ok:own data"
    assert got["read"][str(venv_file)].startswith("ok:")
    assert got["read"][str(system_py)].startswith("ok:")
    for p in blocked:
        assert got["read"][str(p)] in ("FileNotFoundError", "PermissionError"), p
    # The repo root holds nothing but the path to the venv (if the venv lives under it).
    if venv.is_relative_to(ROOT):
        assert got["root"] == [venv.relative_to(ROOT).parts[0]]
    else:
        assert got["root"] in ("FileNotFoundError", "PermissionError")


def test_writes_only_scratch(venv, make_task):
    own = make_task("own.csv", "own data")
    targets = ["/task/x", "/usr/x", "/x", str(venv / "x"), str(own / "x")]
    got = sandbox_json(_code(WRITE, targets + ["/tmp/x"]), cwd=str(own), venv=venv)

    for p in targets:
        assert got[p] != "ok", f"wrote {p}"
    assert not (own / "x").exists() and not (venv / "x").exists()
    assert got["/tmp/x"] == "ok" and got["readback"] == "x"


def test_scratch_lasts_across_one_tasks_calls(venv, make_task):
    own = make_task("own.csv", "own data")
    other = make_task("other.csv", "other data")
    first = sandbox.run("open('/tmp/keep.txt', 'w').write('kept'); print('written')",
                        cwd=str(own), venv=venv)
    assert first.strip() == "written"
    read = "import os; print(open('/tmp/keep.txt').read() if os.path.exists('/tmp/keep.txt') else 'absent')"

    assert sandbox.run(read, cwd=str(own), venv=venv).strip() == "kept"
    assert sandbox.run(read, cwd=str(other), venv=venv).strip() == "absent"
    assert sandbox.run(read, venv=venv).strip() == "absent"
    sandbox.clear_scratch(own)
    assert sandbox.run(read, cwd=str(own), venv=venv).strip() == "absent"
