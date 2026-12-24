"""Metric 4 and the ruling "never falls back to the host": with no engine, no pinned image, a
failed container rule or an engine failure mid-task, a claude-cli run stops (before its first
task where it can) and the client is never started on the host. A fake engine stands in for
Podman, so these run on any machine."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time

import pytest
from container_helpers import FAKE_IMAGE, GOOD_CLIENT_PROBE, GOOD_CODE_PROBE, ROOT

from valuation_bench import adapters, cli, containers, sandbox

TASKS = ROOT / "tasks" / "dev-v0.2"


def _run(out, track="analyst", adapter="claude-cli:haiku", limit=1):
    cli.main(["run", "--tasks", str(TASKS), "--adapter", adapter, "--track", track,
              "--limit", str(limit), "--jobs", "1", "--out", str(out)])


def _stops_before_any_task(tmp_path, host_claude, fake_engine, track="analyst") -> str:
    out = tmp_path / "run"
    with pytest.raises(SystemExit) as exc:
        _run(out, track)
    assert isinstance(exc.value.code, str), "a run that cannot start exits non-zero with a message"
    assert exc.value.code.startswith("containers:")
    assert not host_claude.exists(), "the client was started on the host"
    assert not (out / "replies.jsonl").exists()
    assert not fake_engine.clients()
    return exc.value.code


@pytest.mark.parametrize("track", ["analyst", "closed-book"])
def test_no_engine(tmp_path, host_claude, fake_engine, track):
    (fake_engine.bin_dir / "podman").unlink()  # neither podman nor docker on PATH
    why = _stops_before_any_task(tmp_path, host_claude, fake_engine, track)
    assert "neither podman nor docker" in why


@pytest.mark.parametrize("images", ["", "sha256:" + "cd" * 32], ids=["absent", "pin-mismatch"])
def test_pinned_image_not_present(tmp_path, host_claude, fake_engine, monkeypatch, images):
    monkeypatch.setenv("FAKE_IMAGES", images)  # a build with another ID does not count
    why = _stops_before_any_task(tmp_path, host_claude, fake_engine)
    assert FAKE_IMAGE in why and "not present" in why and "scripts/build-image" in why


@pytest.mark.parametrize("pin", [None, "", "valuation-bench-runner:latest\n"],
                         ids=["missing", "empty", "not-an-id"])
def test_bad_pin_file(tmp_path, host_claude, fake_engine, pin):
    if pin is None:
        containers.LOCK.unlink()
    else:
        containers.LOCK.write_text(pin)
    why = _stops_before_any_task(tmp_path, host_claude, fake_engine)
    assert "image.lock" in why and "scripts/build-image" in why


CODE_FAILS = {
    "caps": ({"no_caps": False}, "CapEff"),
    "no-new-privs": ({"no_new_privs": False}, "NoNewPrivs"),
    "interface": ({"ifaces": ["eth0", "lo"]}, "network interfaces"),
    "connects": ({"net": "connected"}, "connected out"),
    "memory": ({"memory_max": "max"}, "memory limit"),
    "login-env": ({"secret_env": ["CLAUDE_CODE_OAUTH_TOKEN"]}, "login variables"),
}
CLIENT_FAILS = {
    "ledger-port": ({"reachable": ["10.0.2.2"]}, "8082"),
    "login-visible": ({"logins": ["/tmp/.claude"]}, "Claude login is visible"),
    "caps": ({"no_caps": False}, "CapEff"),
}


@pytest.mark.parametrize("case", list(CODE_FAILS))
def test_code_container_rule_missing(tmp_path, host_claude, fake_engine, monkeypatch, case):
    change, msg = CODE_FAILS[case]
    monkeypatch.setenv("FAKE_CODE_OUT", json.dumps({**GOOD_CODE_PROBE, **change}))
    why = _stops_before_any_task(tmp_path, host_claude, fake_engine)
    assert "code container" in why and msg in why


@pytest.mark.parametrize("case", list(CLIENT_FAILS))
def test_client_container_rule_missing(tmp_path, host_claude, fake_engine, monkeypatch, case):
    change, msg = CLIENT_FAILS[case]
    monkeypatch.setenv("FAKE_CLIENT_PROBE", json.dumps({**GOOD_CLIENT_PROBE, **change}))
    why = _stops_before_any_task(tmp_path, host_claude, fake_engine)
    assert "client container" in why and msg in why


def test_ledger_probe_connects_only():
    """The client probe's host-port check opens a TCP connection and sends nothing (the live
    ledger rule). Run here against a local listener on a free port."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port, got = srv.getsockname()[1], []

    def accept():
        conn, _ = srv.accept()
        with conn:
            conn.settimeout(5)
            while data := conn.recv(1024):
                got.append(data)

    t = threading.Thread(target=accept, daemon=True)
    t.start()
    p = subprocess.run([sys.executable, "-I", "-"], input=containers.client_probe_code(port=port),
                       capture_output=True, text=True, timeout=60, check=True)
    t.join(timeout=10)
    srv.close()
    assert "127.0.0.1" in json.loads(p.stdout.strip().splitlines()[-1])["reachable"]
    assert got == [], "the probe sent bytes"


@pytest.fixture
def no_host_sandbox(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the host sandbox ran task code")
    monkeypatch.setattr(sandbox, "run", refuse)


def test_engine_failure_mid_task_is_infra(fake_engine, fake_login, monkeypatch, no_host_sandbox,
                                          host_claude):
    monkeypatch.setenv("FAKE_CLIENT_CODE", "print('VB-CANARY')")
    monkeypatch.setenv("FAKE_CODE_RC", "125")
    with pytest.raises(adapters.InfraError, match="sandbox blocked: code container rc 125"):
        adapters.run("claude-cli:haiku", "p", "analyst")
    (client,) = fake_engine.clients()
    assert client["tool"]["ok"] is False
    assert not host_claude.exists()


def test_engine_failure_mid_task_is_never_scored(tmp_path, fake_engine, fake_login, monkeypatch,
                                                 no_host_sandbox):
    monkeypatch.setenv("FAKE_CLIENT_CODE", "print(1)")
    monkeypatch.setenv("FAKE_CODE_RC", "125")
    out = tmp_path / "run"
    with pytest.raises(SystemExit) as exc:
        _run(out)
    assert exc.value.code == 3  # incomplete: rerun to resume
    assert not (out / "replies.jsonl").exists() and not (out / "summary.json").exists()


def test_closed_book_runs_in_the_client_container(fake_engine, fake_login, host_claude):
    reply, meta = adapters.run("claude-cli:haiku", "p", "closed-book")
    assert reply == "ok" and meta["image_digest"] == FAKE_IMAGE
    (client,) = fake_engine.clients()
    argv = client["argv"]
    assert argv[argv.index("--tools") + 1] == ""
    assert "--allowedTools" not in argv
    assert "/run/vb" not in client["mounts"] and client["mounts"]["/task"] == []
    assert not fake_engine.runs("vb-code-")
    assert not host_claude.exists()


def test_a_login_near_expiry_stops_the_run(tmp_path, fake_engine, fake_login, monkeypatch, capsys):
    creds = containers.credentials_path()
    data = json.loads(creds.read_text())
    data["claudeAiOauth"]["expiresAt"] = int((time.time() + 300) * 1000)  # 5 min < 900 s task
    creds.write_text(json.dumps(data))
    with pytest.raises(adapters.LoginExpired, match="expires in"):
        adapters.run("claude-cli:haiku", "p", "closed-book")
    assert not fake_engine.clients()  # no container got the token
    out = tmp_path / "run"
    with pytest.raises(SystemExit) as exc:
        _run(out, "closed-book", limit=3)
    assert exc.value.code == 3
    said = capsys.readouterr().out
    assert said.count("INCOMPLETE") == 1 and "(login: the Claude login's access token expires" in said
    assert not fake_engine.clients()
