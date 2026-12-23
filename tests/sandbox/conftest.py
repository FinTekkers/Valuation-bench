"""Sandbox test fixtures.

Every test that takes `venv` runs once per sandbox venv: each `--venv PATH`, else each entry of
$VB_SANDBOX_VENVS (colon-separated), else the default sandbox (.sandbox, or $VB_SANDBOX). A new
venv needs only a new entry. It must be built from the system Python under /usr (its
pyvenv.cfg `home` must point there), live outside /tmp, and hold numpy.

These tests need `sudo -n unshare` on the host. Where the sandbox cannot be set up they fail
with "blocked: <reason>"; they never skip.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from valuation_bench import sandbox
from valuation_bench.cli import task_workdir

ROOT = Path(__file__).resolve().parents[2]
_preflight: dict[Path, str | None] = {}


def sandbox_venvs(config) -> list[str]:
    given = config.getoption("--venv") or [
        p for p in os.environ.get("VB_SANDBOX_VENVS", "").split(":") if p]
    return given or [str(sandbox.SANDBOX)]


def pytest_generate_tests(metafunc):
    if "venv" in metafunc.fixturenames:
        paths = sandbox_venvs(metafunc.config)
        default = str(sandbox.SANDBOX)
        ids = [".sandbox" if p == default else p for p in paths]
        metafunc.parametrize("venv", paths, ids=ids, indirect=True)


def ready_venv(path: Path) -> Path:
    """`path` once the sandbox runs with it, else fail the test as blocked."""
    if path not in _preflight:
        reason = None
        try:
            if path == sandbox.SANDBOX.resolve():
                sandbox.ensure()
            if not (path / "bin" / "python").exists():
                reason = f"venv {path} has no bin/python; build it from the system Python first"
            else:
                sandbox.check(path)
        except (sandbox.SandboxUnavailable, OSError) as exc:
            reason = str(exc)
        _preflight[path] = reason
    if _preflight[path]:
        pytest.fail(f"blocked: {_preflight[path]}", pytrace=False)
    return path


@pytest.fixture
def venv(request) -> Path:
    return ready_venv(Path(request.param).resolve())


@pytest.fixture
def default_venv() -> Path:
    return ready_venv(sandbox.SANDBOX.resolve())


@pytest.fixture
def make_task(tmp_path):
    """Build task folders the way a real run does (cli.task_workdir); remove them afterwards."""
    made = []

    def make(name: str, content: str) -> Path:
        tasks = tmp_path / f"tasks-{len(made)}"
        (tasks / "files" / "t").mkdir(parents=True)
        (tasks / "files" / "t" / name).write_text(content)
        wd = Path(task_workdir(tasks, {"id": "t", "files": [{"name": name}]}))
        made.append(wd)
        return wd

    yield make
    for wd in made:
        sandbox.clear_scratch(wd)
        shutil.rmtree(wd, ignore_errors=True)
