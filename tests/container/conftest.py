"""Container test fixtures.

Tests that take `runtime` start real containers: they need Podman or Docker and the image pinned
in container/image.lock (scripts/build-image). Where those are missing they fail with
"blocked: <reason>"; they never skip. The pin is per machine, so elsewhere they show blocked.

Tests that take `fake_engine` run anywhere: a fake `podman` first on PATH logs every call.
"""
from __future__ import annotations

import json
import shutil
import time
import uuid
from pathlib import Path

import pytest
from container_helpers import (
    FAKE_IMAGE,
    GOOD_CLIENT_PROBE,
    GOOD_CODE_PROBE,
    FakeEngine,
    write_fake_claude,
    write_fake_engine,
)

from valuation_bench import containers, kits, sandbox
from valuation_bench.cli import task_workdir

_preflight: dict[str, object] = {}


@pytest.fixture(autouse=True)
def _fresh_preflight():
    containers.reset()
    yield
    containers.reset()


@pytest.fixture
def runtime() -> containers.Runtime:
    """The real engine and pinned image, with the plain kit's container venv ready and both
    containers' rules checked, else the test fails as blocked."""
    if "rt" not in _preflight:
        try:
            _preflight["rt"] = containers.preflight(kits.PLAIN, "analyst")[0]
        except (containers.ContainerUnavailable, sandbox.KitUnavailable) as exc:
            _preflight["rt"] = f"{exc}"
    rt = _preflight["rt"]
    if isinstance(rt, str):
        pytest.fail(f"blocked: {rt}", pytrace=False)
    return rt


@pytest.fixture
def token() -> str:
    return f"vb-test-token-{uuid.uuid4().hex}"


@pytest.fixture
def fake_login(tmp_path, monkeypatch, token) -> str:
    """A Claude login with `token` as its access token, valid for a day."""
    d = tmp_path / "claude-config"
    d.mkdir()
    (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": token, "refreshToken": "vb-test-refresh",
        "expiresAt": int((time.time() + 86400) * 1000)}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(d))
    return token


@pytest.fixture
def host_claude(tmp_path) -> Path:
    """The marker a `claude` started on the host would leave."""
    return tmp_path / "host-claude-started"


@pytest.fixture
def fake_engine(tmp_path, monkeypatch, host_claude) -> FakeEngine:
    """A fake podman (and a host `claude` that must never start) alone on PATH, the pin set to
    FAKE_IMAGE, and probes that report every rule in place."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_fake_engine(bin_dir)
    write_fake_claude(bin_dir, host_claude)
    lock = tmp_path / "image.lock"
    lock.write_text(FAKE_IMAGE + "\n")
    monkeypatch.setattr(containers, "LOCK", lock)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "engine.log"))
    monkeypatch.setenv("FAKE_IMAGES", FAKE_IMAGE)
    monkeypatch.setenv("FAKE_CODE_OUT", json.dumps(GOOD_CODE_PROBE))
    monkeypatch.setenv("FAKE_CLIENT_PROBE", json.dumps(GOOD_CLIENT_PROBE))
    for k in ("FAKE_CODE_RC", "FAKE_CLIENT_CODE", "FAKE_CLI_OUT", "FAKE_CLI_RC"):
        monkeypatch.delenv(k, raising=False)
    # No venv is built: the fake engine has no Python to build it with.
    monkeypatch.setattr(containers, "prepare_kit", lambda rt, kit: None)
    return FakeEngine(bin_dir, tmp_path / "engine.log")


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
