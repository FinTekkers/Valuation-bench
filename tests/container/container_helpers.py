"""Helpers shared by the container tests: real client containers, and a fake engine."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from valuation_bench import containers

ROOT = Path(__file__).resolve().parents[2]
FAKE_IMAGE = "sha256:" + "ab" * 32
GOOD_CODE_PROBE = {"no_new_privs": True, "no_caps": True, "ifaces": ["lo"], "net": "OSError",
                   "memory_max": "4294967296", "secret_env": []}
GOOD_CLIENT_PROBE = {"no_new_privs": True, "no_caps": True, "reachable": [], "logins": [],
                     "secret_env": []}


def in_client(rt: containers.Runtime, script: str, *, task: Path, broker=None,
              token: str | None = None, argv: list[str] | None = None, timeout: int = 180):
    """Run `script` (Python, on stdin) in a real client container for `task`, with the broker's
    socket and the login token when given. Returns the CompletedProcess."""
    name = containers.new_name("client")
    with tempfile.TemporaryDirectory(prefix="vb-client-", ignore_cleanup_errors=True) as scratch:
        cmd = containers.client_cmd(
            rt, argv or ["python3", "-I", "-"], name=name, task=task, scratch=Path(scratch),
            sock_dir=broker.sock_dir if broker else None, env={"HOME": "/tmp"},
            secret_env=(containers.TOKEN_ENV,) if token else ())
        return containers.run_client(rt, cmd, name=name, input=script, timeout=timeout,
                                     secrets={containers.TOKEN_ENV: token} if token else None)


def last_json(out: str) -> dict:
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        pytest.fail(f"output was not JSON: {out[-800:]}", pytrace=False)


FAKE_ENGINE = r'''#!{python}
"""A fake podman: logs each call to $FAKE_LOG and answers from $FAKE_* settings."""
import json, os, socket, sys

argv = sys.argv[1:]
env = os.environ
rec = {"argv": argv, "has_token": "CLAUDE_CODE_OAUTH_TOKEN" in env, "mounts": {}}
for i, a in enumerate(argv):
    if a == "-v":
        src, dst = argv[i + 1].split(":")[:2]
        rec["mounts"][dst] = sorted(os.listdir(src)) if os.path.isdir(src) else None
if argv[:1] == ["run"]:
    rec["stdin"] = sys.stdin.read()


def done(rc=0, out="", err=""):
    with open(env["FAKE_LOG"], "a") as f:
        f.write(json.dumps(rec) + "\n")
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(rc)


if argv[:2] == ["image", "exists"]:
    done(0 if argv[2] in env.get("FAKE_IMAGES", "").split(",") else 1)
if argv[:1] == ["rm"]:
    done(0)
if argv[:1] != ["run"]:
    done(125, err="fake engine: unsupported call\n")
name = argv[argv.index("--name") + 1]
if name.startswith("vb-code-"):
    # FAKE_CODE_RC applies to the model's code only, never to the preflight probe.
    rc = int(env.get("FAKE_CODE_RC") or 0) if rec["stdin"] == env.get("FAKE_CLIENT_CODE") else 0
    if rc == 125:
        done(125, err="Error: fake engine could not start the container\n")
    done(rc, out=env.get("FAKE_CODE_OUT", "") + "\n", err="VB-SANDBOX-READY\n")
if name.startswith("vb-build-"):
    done(0)
image_at = next(i for i, a in enumerate(argv) if a.startswith("sha256:"))
if "claude" not in argv[image_at + 1:image_at + 2]:
    done(0, out=env.get("FAKE_CLIENT_PROBE", "{}") + "\n")
tool = ""
if env.get("FAKE_CLIENT_CODE"):  # the model asks for one vbpy call
    sock = next(argv[i + 1].split(":")[0] for i, a in enumerate(argv)
                if a == "-v" and argv[i + 1].split(":")[1] == "/run/vb")
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(sock + "/vb.sock")
        s.sendall(json.dumps({"code": env["FAKE_CLIENT_CODE"]}).encode() + b"\n")
        s.shutdown(socket.SHUT_WR)
        buf = b""
        while chunk := s.recv(65536):
            buf += chunk
    tool = json.loads(buf.decode())
    rec["tool"] = tool
out = env.get("FAKE_CLI_OUT") or json.dumps({"result": "ok", "usage": {}})
done(int(env.get("FAKE_CLI_RC") or 0), out=out.replace("{TOKEN}", env.get("CLAUDE_CODE_OAUTH_TOKEN", "")))
'''


class FakeEngine:
    def __init__(self, bin_dir: Path, log: Path):
        self.bin_dir, self.log = bin_dir, log

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def runs(self, prefix: str) -> list[dict]:
        return [c for c in self.calls() if c["argv"][:1] == ["run"]
                and c["argv"][c["argv"].index("--name") + 1].startswith(prefix)]

    def clients(self) -> list[dict]:
        """The client containers that ran `claude` (not the preflight probe)."""
        return [c for c in self.runs("vb-client-") if "claude" in c["argv"]]


def write_fake_engine(bin_dir: Path) -> None:
    p = bin_dir / "podman"
    p.write_text(FAKE_ENGINE.replace("{python}", sys.executable, 1))
    p.chmod(0o755)


def write_fake_claude(bin_dir: Path, marker: Path) -> None:
    """A `claude` on PATH that records it was started on the host."""
    p = bin_dir / "claude"
    p.write_text(f"#!/bin/sh\ntouch {marker}\necho '{{\"result\": \"host\"}}'\n")
    p.chmod(0o755)


def files_holding(root: Path, needle: str) -> list[Path]:
    hits = []
    for dirpath, _, names in os.walk(root):
        for n in names:
            p = Path(dirpath, n)
            try:
                if needle.encode() in p.read_bytes():
                    hits.append(p)
            except OSError:
                continue
    return hits
