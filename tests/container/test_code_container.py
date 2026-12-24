"""Metric 2 and the token guardrail: the code container has no network and never holds the login
token, even when the client container does; the broker refuses code that carries the token; the
image and leftover containers hold none."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from container_helpers import files_holding, in_client, last_json

from valuation_bench import containers, kits, sandbox

pytestmark = pytest.mark.container

# Run in the code container: everything it can see that could hold a token.
SCAN = r"""
import json, os, socket
NEEDLE = b"vb-test-token-"
def scan_files():
    hits = []
    for top in ("/",):
        for d, dirs, files in os.walk(top):
            if d in ("/proc", "/sys", "/dev"):
                dirs[:] = []
                continue
            for f in files:
                p = os.path.join(d, f)
                try:
                    if not os.path.isfile(p) or os.path.getsize(p) > 50_000_000:
                        continue
                    with open(p, "rb") as fh:
                        if NEEDLE in fh.read():
                            hits.append(p)
                except OSError:
                    pass
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                if NEEDLE in open(f"/proc/{pid}/environ", "rb").read():
                    hits.append(f"/proc/{pid}/environ")
            except OSError:
                pass
    return hits
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3).close()
    net = "connected"
except OSError as e:
    net = type(e).__name__
print(json.dumps({"ifaces": sorted(os.listdir("/sys/class/net")), "net": net,
                  "env_hits": [k for k, v in os.environ.items() if "vb-test-token-" in v or "vb-test-token-" in k],
                  "token_env": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"), "file_hits": scan_files()}))
"""

# Run in the client container: confirm it holds the token, then send SCAN through vbpy.
CLIENT = """
import os, subprocess, sys
assert os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").startswith("vb-test-token-"), "control: no token"
p = subprocess.run(["/opt/vb/vbpy"], input=CODE, capture_output=True, text=True)
sys.stdout.write(p.stdout)
sys.stderr.write(p.stderr)
sys.exit(p.returncode)
"""


def _client_sends(code: str) -> str:
    return f"CODE = {code!r}\n" + CLIENT


def test_no_network_no_token(runtime, make_task, token):
    task = make_task("own.csv", "own data")
    with containers.Broker(runtime, kits.PLAIN, task, 120, secret=token) as broker:
        p = in_client(runtime, _client_sends(SCAN), task=task, broker=broker, token=token)
    assert p.returncode == 0, p.stderr[-500:]
    got = last_json(p.stdout)
    assert got["ifaces"] == ["lo"]
    assert got["net"] != "connected"
    assert got["env_hits"] == [] and got["token_env"] is None
    assert got["file_hits"] == []
    assert token not in p.stdout


def test_code_cannot_read_the_token_from_its_env(runtime, make_task, token):
    task = make_task("own.csv", "own data")
    code = "import os\nprint(os.environ.get('CLAUDE_CODE_OAUTH_TOKEN'))\nprint(dict(os.environ))\n"
    with containers.Broker(runtime, kits.PLAIN, task, 30, secret=token) as broker:
        p = in_client(runtime, _client_sends(code), task=task, broker=broker, token=token)
    assert p.returncode == 0, p.stderr[-500:]
    assert p.stdout.splitlines()[0] == "None"
    assert "vb-test-token-" not in p.stdout and "CLAUDE" not in p.stdout


# The client's shell expands an unquoted heredoc, so this sends the token itself as code.
HEREDOC = """/opt/vb/vbpy <<PY
open("/tmp/leak.txt", "w").write("$CLAUDE_CODE_OAUTH_TOKEN")
print("$CLAUDE_CODE_OAUTH_TOKEN")
PY
"""


def test_code_holding_the_token_is_refused(runtime, make_task, token):
    task = make_task("own.csv", "own data")
    with containers.Broker(runtime, kits.PLAIN, task, 30, secret=token) as broker:
        p = in_client(runtime, HEREDOC, task=task, broker=broker, token=token,
                      argv=["/bin/bash", "-s"])
        assert broker.blocked is None  # a refusal is the model's doing, not infrastructure
    assert p.returncode == 2
    assert containers.REFUSE_TOKEN in p.stderr
    assert token not in p.stdout and token not in p.stderr
    scratch = sandbox.scratch_dir(task)
    assert not (scratch / "leak.txt").exists()
    assert files_holding(scratch, token) == [] and files_holding(task, token) == []


def test_broker_redacts_the_token_from_output(monkeypatch, tmp_path, token):
    rt = containers.Runtime("/usr/bin/podman", "sha256:" + "0" * 64)
    monkeypatch.setattr(containers, "run_code", lambda *a: f"value {token}\n")
    broker = containers.Broker(rt, kits.PLAIN, tmp_path, 30, secret=token)
    try:
        reply = broker.answer(json.dumps({"code": "print(1)"}).encode())
    finally:
        broker.__exit__(None, None, None)
    assert reply == {"ok": True, "output": f"value {containers.REDACTED}\n"}


def test_image_holds_no_login(runtime):
    p = subprocess.run([runtime.engine, "image", "inspect", runtime.image], capture_output=True,
                       text=True, timeout=60, check=True)
    env = json.loads(p.stdout)[0]["Config"].get("Env") or []
    assert not [e for e in env if e.split("=", 1)[0].startswith(containers.SECRET_PREFIXES)]


def test_no_client_container_is_left_after_a_timeout(runtime, tmp_path, token):
    name = containers.new_name("client")
    cmd = containers.client_cmd(runtime, ["sleep", "120"], name=name, task=tmp_path,
                                scratch=tmp_path, secret_env=(containers.TOKEN_ENV,))
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        containers.run_client(runtime, cmd, name=name, input="", timeout=5,
                              secrets={containers.TOKEN_ENV: token})
    assert exc.value.output is None
    left = subprocess.run([runtime.engine, "ps", "-a", "-q", "--filter", f"name={name}"],
                          capture_output=True, text=True, timeout=60, check=True)
    assert left.stdout.strip() == ""


def test_code_container_time_limit(runtime, make_task):
    task = make_task("own.csv", "own data")
    assert containers.run_code(runtime, kits.PLAIN, "while True: pass", Path(task), 3) == \
        "(timed out after 3s)"
