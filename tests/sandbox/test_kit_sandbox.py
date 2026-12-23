"""Kits in the real sandbox: `import fintekkers` works only under ledger-models, at a version at
or above the minimum, through every entry point a run uses; the docs sit read-only at one fixed
path; and neither kit reaches a FinTekkers service or PyPI.

The ledger-models venv is upgraded from PyPI on the host first (sandbox.prepare), as a run does;
without PyPI or `sudo -n unshare` these tests fail as blocked, never skip.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest
from sandbox_helpers import ROOT, sandbox_json

from valuation_bench import adapters, cli, kits, sandbox

pytestmark = pytest.mark.sandbox

IMPORT = """
import json
try:
    import fintekkers, importlib.metadata as m
    print(json.dumps({"version": m.version("fintekkers-ledger-models")}))
except ModuleNotFoundError as e:
    print(json.dumps({"error": type(e).__name__, "name": e.name}))
"""

# Connects only, never a request: ledger 8082 and broker 8085 are the live site on the host.
TARGETS = [("127.0.0.1", 8082), ("127.0.0.1", 8085), ("pypi.org", 443)]
CONNECT = f"""
import json, socket
out = {{}}
for host, port in {TARGETS!r}:
    try:
        socket.create_connection((host, port), timeout=3).close()
        out[f"{{host}}:{{port}}"] = "connected"
    except OSError as e:
        out[f"{{host}}:{{port}}"] = type(e).__name__
print(json.dumps(out))
"""

DOCS = f"""
import json, os
p = {kits.DOCS_MOUNT!r}
out = {{"exists": os.path.isdir(p)}}
if out["exists"]:
    out["source"] = open(os.path.join(p, "SOURCE")).read()
    out["count"] = sum(len(f) for _, _, f in os.walk(p))
    try:
        open(os.path.join(p, "x"), "w").write("x")
        out["write"] = "ok"
    except OSError as e:
        out["write"] = type(e).__name__
print(json.dumps(out))
"""


def _assert_import(kit: kits.Kit, got: dict) -> None:
    if kit.dist:
        assert "version" in got, got
        assert kits.vtuple(got["version"]) >= kits.vtuple(kits.LEDGER_MODELS_MIN)
        assert got["version"] == sandbox.installed_version(kit)
    else:
        assert got == {"error": "ModuleNotFoundError", "name": "fintekkers"}


def test_import_fintekkers_only_under_ledger_models(kit, make_task):
    wd = make_task("own.csv", "own data")
    _assert_import(kit, sandbox_json(IMPORT, cwd=str(wd), kit=kit))


def test_docs_are_read_only_at_one_fixed_path(kit):
    got = sandbox_json(DOCS, kit=kit)
    if kit.docs:
        assert got["exists"] and got["source"] == (kit.docs / "SOURCE").read_text()
        assert got["count"] == sum(1 for p in kit.docs.rglob("*") if p.is_file())
        assert got["write"] != "ok" and not (kit.docs / "x").exists()
    else:
        assert got == {"exists": False}


def test_no_fintekkers_service_or_pypi(kit):
    got = sandbox_json(CONNECT, kit=kit)
    assert set(got) == {f"{h}:{p}" for h, p in TARGETS}
    assert "connected" not in got.values(), got


@pytest.mark.parametrize("vb_kit", ["ledger-models", "plain", None])
def test_vbpy_follows_vb_kit(vb_kit, ready_kit):
    kit = ready_kit(vb_kit or "plain")
    env = {k: v for k, v in os.environ.items() if k not in ("VB_KIT", "VB_WORKDIR")}
    if vb_kit:
        env["VB_KIT"] = vb_kit
    p = subprocess.run([str(adapters.VBPY), "-c", IMPORT], capture_output=True, text=True, timeout=300,
                       check=False, env=env, cwd=ROOT)
    assert p.returncode == 0, p.stderr[-300:]
    _assert_import(kit, json.loads(p.stdout.strip().splitlines()[-1]))


def test_vbpy_refuses_an_unknown_kit():
    p = subprocess.run([str(adapters.VBPY), "-c", "print('ran')"], capture_output=True, text=True,
                       timeout=120, check=False, env={**os.environ, "VB_KIT": "bogus"}, cwd=ROOT)
    assert p.returncode == 2 and "ran" not in p.stdout and "unknown kit" in p.stderr


def test_a_real_run_records_the_version_the_sandbox_loaded(kit, tmp_path, monkeypatch):
    """cli run with the real prepare: what task code imports is what summary.json records."""
    printed = {}

    def model(adapter, prompt, track, workdir=None, **kw):
        out = sandbox.run(IMPORT, cwd=workdir, kit=kits.get(kw["kit"]))
        printed.update(json.loads(out.strip().splitlines()[-1]))
        return "no answer", {}

    monkeypatch.setattr(adapters, "run", model)
    out = tmp_path / "run"
    cli.main(["run", "--tasks", str(ROOT / "tasks" / "dev-v0.2"), "--adapter", "x:y", "--track",
              "analyst", "--kit", kit.name, "--limit", "1", "--out", str(out)])
    summary = json.loads((out / "summary.json").read_text())
    assert summary["kit"] == kit.name and "ledger_models_version" in summary
    _assert_import(kit, printed)
    assert summary["ledger_models_version"] == printed.get("version")  # null under plain
