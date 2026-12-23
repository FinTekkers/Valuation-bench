"""The venv parameter: every per-venv sandbox test is collected once per venv, from `--venv`
or from $VB_SANDBOX_VENVS."""
from __future__ import annotations

import os
import subprocess
import sys

from sandbox_helpers import ROOT

PER_VENV = ("test_only_own_files", "test_writes_only_scratch", "test_no_network", "test_own_proc",
            "test_no_privs", "test_timeout_kept")


def _collect(args: list[str], env: dict) -> list[str]:
    p = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                        *args, "tests/sandbox"], cwd=ROOT, capture_output=True, text=True,
                       timeout=120, check=False, env=env)
    assert p.returncode == 0, p.stdout[-500:] + p.stderr[-500:]
    return p.stdout.splitlines()


def _assert_once_per_venv(ids: list[str]) -> None:
    for test in PER_VENV:
        got = sorted(i.rsplit("[", 1)[1].rstrip("]") for i in ids if f"::{test}[" in i)
        assert got == ["/venv/a", "/venv/b"], (test, got)


def test_venv_option_parametrizes_each_test():
    env = {k: v for k, v in os.environ.items() if k != "VB_SANDBOX_VENVS"}
    _assert_once_per_venv(_collect(["--venv", "/venv/a", "--venv", "/venv/b"], env))


def test_venv_env_parametrizes_each_test():
    _assert_once_per_venv(_collect([], {**os.environ, "VB_SANDBOX_VENVS": "/venv/a:/venv/b"}))
