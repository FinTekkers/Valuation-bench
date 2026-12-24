"""Guardrail 3: when any sandbox rule cannot be put in place the code never runs, and every
entry point reports infrastructure, never a gradable reply."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from sandbox_helpers import ROOT

from valuation_bench import adapters, sandbox

CANARY = "VB-CANARY-SHOULD-NOT-RUN"
CODE = f"print({CANARY!r})"


@pytest.fixture
def fake_sudo(tmp_path, monkeypatch):
    """A `sudo` that refuses, first on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sudo").write_text("#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n")
    (bin_dir / "sudo").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{Path('/usr/bin')}:{Path('/bin')}")
    return bin_dir


@pytest.fixture
def fake_venv():
    """A venv-shaped folder outside /tmp (the sandbox refuses venvs under /tmp)."""
    base = ROOT / ".pytest_cache"
    base.mkdir(exist_ok=True)
    d = Path(tempfile.mkdtemp(prefix="vb-fake-venv-", dir=base))
    (d / "bin").mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _assert_blocked(**kw) -> str:
    with pytest.raises(sandbox.SandboxUnavailable) as exc:
        sandbox.run(CODE, **kw)
    assert CANARY not in str(exc.value)
    return str(exc.value)


def test_sudo_refused(fake_sudo, tmp_path):
    assert "password is required" in _assert_blocked(venv=tmp_path)


@pytest.mark.sandbox
def test_task_folder_missing(default_venv, tmp_path):
    assert "task folder" in _assert_blocked(cwd=str(tmp_path / "gone"), venv=default_venv)


@pytest.mark.sandbox
def test_venv_python_missing(fake_venv):
    (fake_venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    assert "bin/python is missing" in _assert_blocked(venv=fake_venv)


@pytest.mark.sandbox
def test_venv_home_outside_usr(fake_venv):
    (fake_venv / "pyvenv.cfg").write_text("home = /home/someone/.pyenv/versions/3.12/bin\n")
    (fake_venv / "bin" / "python").symlink_to("/usr/bin/python3")
    assert "system Python" in _assert_blocked(venv=fake_venv)


def test_check_rejects_missing_privilege_flags(monkeypatch):
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: "NoNewPrivs:\t0\nCapEff:\t000001ffffffffff\n")
    with pytest.raises(sandbox.SandboxUnavailable, match="NoNewPrivs"):
        sandbox.check()
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: "NoNewPrivs:\t1\nCapEff:\t000001ffffffffff\n")
    with pytest.raises(sandbox.SandboxUnavailable, match="CapEff"):
        sandbox.check()
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: "NoNewPrivs:\t1\nCapEff:\t0000000000000000\n")
    sandbox.check()


def _refuse(*a, **k):
    raise sandbox.SandboxUnavailable("test: refused")


def test_claude_cli_never_starts_without_sandbox(monkeypatch):
    from valuation_bench import containers

    def refuse(*a, **k):
        raise containers.ContainerUnavailable("test: refused")

    started = []
    monkeypatch.setattr(containers, "require", refuse)
    monkeypatch.setattr(adapters.subprocess, "run", lambda *a, **k: started.append(a))
    monkeypatch.setattr(containers.subprocess, "run", lambda *a, **k: started.append(a))
    with pytest.raises(adapters.InfraError, match="sandbox blocked"):
        adapters.run("claude-cli:sonnet", "prompt", "analyst")
    assert not started


def test_anthropic_tool_call_without_sandbox_is_infra(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(sandbox, "run", _refuse)
    reply = {"content": [{"type": "tool_use", "id": "t1", "name": "run_python",
                          "input": {"code": CODE}}], "usage": {}}
    monkeypatch.setattr(adapters, "_post", lambda *a: reply)
    with pytest.raises(adapters.InfraError, match="sandbox blocked"):
        adapters.run("anthropic:test-model", "prompt", "analyst")


def test_openai_tool_call_without_sandbox_is_infra(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(sandbox, "run", _refuse)
    call = {"id": "c1", "type": "function",
            "function": {"name": "run_python", "arguments": f'{{"code": "{CANARY}"}}'}}
    reply = {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}], "usage": {}}
    monkeypatch.setattr(adapters, "_post", lambda *a: reply)
    with pytest.raises(adapters.InfraError, match="sandbox blocked"):
        adapters.run("openai:test-model", "prompt", "analyst")


def test_vbpy_without_sandbox_exits_2(fake_sudo, tmp_path):
    venv = tmp_path / "venv"  # looks built, so vbpy does not build a real one first
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").touch()
    p = subprocess.run([str(adapters.VBPY)], input=CODE, capture_output=True, text=True,
                       timeout=60, check=False, env={**os.environ, "VB_SANDBOX": str(venv)})
    assert p.returncode == 2
    assert p.stderr.startswith("sandbox blocked:")
    assert CANARY not in p.stdout
