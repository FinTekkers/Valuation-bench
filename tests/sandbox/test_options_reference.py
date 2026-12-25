"""Guardrail: every option practice answer can be worked out from the shipped book.json with numpy
alone. The numpy reference (VB-18's CRR tree and zero curve, and the template's own sums) runs in
the plain-kit sandbox, which has no QuantLib, in a working directory holding only the task's
files, within the task's own sandbox call limit; it must match every answer within tolerance.

The sandbox has no valuation_bench, so the reference's source files are sent in with the code.
Failure messages name task ids and outputs only, never answer values.
"""
from __future__ import annotations

import json
import os
import shutil

import pytest
from sandbox_helpers import ROOT, sandbox_json

from valuation_bench import sandbox
from valuation_bench.cli import answers_for, load_dir, task_workdir
from valuation_bench.core import Tolerance

pytestmark = pytest.mark.sandbox

TASKS = ROOT / "tasks" / "practice-options"
PRACTICE = load_dir(TASKS)
SRC = ROOT / "src" / "valuation_bench"
MODULES = [  # (module, source file or None for a package), parents first
    ("valuation_bench", None), ("valuation_bench.core", "core.py"),
    ("valuation_bench.american", None), ("valuation_bench.american.inputs", "american/inputs.py"),
    ("valuation_bench.american.engine_crr", "american/engine_crr.py"),
    ("valuation_bench.templates", None),
    ("valuation_bench.templates.options_portfolio", "templates/options_portfolio.py"),
]

SCRIPT = """
import importlib.util, json, os, sys, types
for name, path, src in MODULES:
    m = types.ModuleType(name)
    m.__file__ = "/vb/" + (path or name.replace(".", "/") + "/__init__.py")
    if src is None:
        m.__path__ = []
    sys.modules[name] = m
    if "." in name:
        parent, _, child = name.rpartition(".")
        setattr(sys.modules[parent], child, m)
    if src is not None:
        exec(compile(src, m.__file__, "exec"), m.__dict__)
op = sys.modules["valuation_bench.templates.options_portfolio"]
print(json.dumps({"files": sorted(os.listdir(".")),
                  "quantlib": importlib.util.find_spec("QuantLib") is not None,
                  "values": op.reference("book.json")}))
"""


@pytest.fixture
def workdir(request):
    wd = task_workdir(TASKS, PRACTICE[request.param])
    yield wd
    sandbox.clear_scratch(wd)
    shutil.rmtree(wd, ignore_errors=True)


def test_book_holds_what_the_question_cites():
    for tid in PRACTICE:
        rows = json.loads((TASKS / "files" / tid / "book.json").read_text())["rows"]
        kinds = {r["kind"] for r in rows}
        assert {"option", "stock", "rate", "dividend"} <= kinds, tid
        assert all(r["curve"] == "par_yield" and "par_yield_pct" in r for r in rows if r["kind"] == "rate")
        assert all("ex_date" in r and "amount_per_share" in r for r in rows if r["kind"] == "dividend")
        assert all("value_usd" in r and "shares_per_contract" in r for r in rows if r["kind"] == "option")


@pytest.mark.parametrize("workdir", sorted(PRACTICE), indirect=True)
def test_numpy_reference_from_book_json_alone(workdir, default_venv, request):
    tid = request.node.callspec.params["workdir"]
    task = PRACTICE[tid]
    assert os.listdir(workdir) == ["book.json"]
    modules = [(n, p, (SRC / p).read_text() if p else None) for n, p in MODULES]
    out = sandbox_json(f"MODULES = {modules!r}\n" + SCRIPT, cwd=workdir,
                       timeout=task["limits"]["sandbox_s"])
    assert out["files"] == ["book.json"] and out["quantlib"] is False
    record = answers_for({tid: task}, None, TASKS)[tid]
    got = out["values"]
    assert set(got) == set(record["answers"]), tid
    for name, want in record["answers"].items():
        if not Tolerance(**record["tolerances"][name]).ok(got[name], want, record["units"][name]):
            pytest.fail(f"{tid}: {name} from book.json with numpy is outside tolerance", pytrace=False)
