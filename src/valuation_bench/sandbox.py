"""The analyst track's Python sandbox: numpy only, time-limited, and walled off from the host.

Each call is limited to 60 seconds unless the caller passes its own `timeout` or (for `vbpy`)
$VB_SANDBOX_S holds the task's limit.

`vbpy` (scripts/vbpy) and the API adapters run task code through run(). The code runs with the
sandbox venv's interpreter (numpy and nothing else, so finance libraries such as QuantLib are
unavailable by construction) under these rules, set up by sandbox_init.py:

- Files: it sees only its own task folder (read-only, as the working directory /task), the
  chosen venv and the system Python under /usr. The repo, $HOME, answers and other tasks'
  folders do not exist inside the sandbox.
- Scratch: /tmp is the only writable place. With a task folder it is that task's own scratch
  folder, kept across the task's calls (clear_scratch() removes it); without one it is a fresh
  tmpfs per call.
- Network: a new network namespace with only `lo`, so no connection and no DNS.
- Processes: a new PID namespace with its own /proc; host processes are not visible.
- Privileges: it runs as the calling user with no_new_privs, no capabilities and no
  supplementary groups; every mount is nosuid, so `sudo` fails.

Fail closed: if any rule cannot be put in place, run() raises SandboxUnavailable and the code
never runs. The venv must be built from the system Python under /usr.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SANDBOX = Path(os.environ.get("VB_SANDBOX", ROOT / ".sandbox"))
INIT = Path(__file__).resolve().with_name("sandbox_init.py")
READY = "VB-SANDBOX-READY\n"
TIMED_OUT = 137  # `timeout -s KILL` killed the code
GRACE = 5  # seconds the outer subprocess limit allows beyond `timeout`, a backstop only
STATUS_FLAGS = ("NoNewPrivs:\t1", "CapEff:\t0000000000000000")


class SandboxUnavailable(RuntimeError):
    """A sandbox rule could not be put in place, so the code was not run."""


def ensure() -> Path:
    py = SANDBOX / "bin" / "python"
    if not py.exists():
        subprocess.run([sys.executable, "-m", "venv", str(SANDBOX)], check=True)
        subprocess.run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", "numpy"],
                       check=True)
    return py


def scratch_dir(cwd: str | os.PathLike) -> Path:
    """The task's scratch folder on the host: beside its task folder, never inside it."""
    p = Path(cwd).resolve()
    return p.with_name(p.name + ".scratch")


def clear_scratch(cwd: str | os.PathLike | None) -> None:
    """Remove the task's scratch folder once its last call is done."""
    if cwd:
        shutil.rmtree(scratch_dir(cwd), ignore_errors=True)


class _Default(int):
    """The default call limit, told apart from an explicit `timeout=60`."""


DEFAULT_S = _Default(60)


def call_limit(timeout: int) -> int:
    """`timeout` if given; for the default, $VB_SANDBOX_S (a task's own limit, which the CLI
    adapter passes to vbpy) read at call time, else 60."""
    if type(timeout) is _Default:
        return int(os.environ.get("VB_SANDBOX_S") or timeout)
    return timeout


def run(code: str, timeout: int = DEFAULT_S, cwd: str | None = None, venv: Path | None = None) -> str:
    """Run `code` in the sandbox with `cwd` (the task's data files; default $VB_WORKDIR) as its
    working directory; return stdout/stderr. Raises SandboxUnavailable, never runs the code
    with a rule missing."""
    timeout = call_limit(timeout)
    cwd = cwd or os.environ.get("VB_WORKDIR") or None
    if venv is None:
        try:
            ensure()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SandboxUnavailable(f"cannot build the sandbox venv {SANDBOX}: {exc}") from exc
        venv = SANDBOX
    venv = Path(venv).resolve()
    cmd = ["sudo", "-n", "unshare", "-n", "-p", "-f", "-m", "-i", "-u", "--kill-child", "--",
           "/usr/bin/python3", "-I", str(INIT), "--venv", str(venv), "--uid", str(os.getuid()),
           "--gid", str(os.getgid()), "--timeout", str(max(1, timeout - 1))]
    if cwd:
        task = Path(cwd).resolve()
        scratch = scratch_dir(task)
        try:
            scratch.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise SandboxUnavailable(f"cannot create the scratch folder {scratch}: {exc}") from exc
        cmd += ["--task", str(task), "--scratch", str(scratch)]
    with tempfile.TemporaryDirectory(prefix="vb-root-") as root:
        cmd += ["--root", root]
        try:
            p = subprocess.run(cmd, input=code, capture_output=True, text=True,
                               timeout=timeout + GRACE, check=False, cwd="/")
        except subprocess.TimeoutExpired:
            return f"(timed out after {timeout}s)"
        except OSError as exc:
            raise SandboxUnavailable(f"cannot start the sandbox: {exc}") from exc
    launcher, ready, stderr = p.stderr.partition(READY)
    if not ready:
        raise SandboxUnavailable(f"rc {p.returncode}: {launcher.strip()[-500:] or 'no output'}")
    if p.returncode == TIMED_OUT:
        return f"(timed out after {timeout}s)"
    out = (p.stdout + stderr)[-8000:]
    return out if out.strip() else "(no output)"


def check(venv: Path | None = None) -> None:
    """Raise SandboxUnavailable unless code runs with no_new_privs and no capabilities."""
    out = run("print(open('/proc/self/status').read())", timeout=30, venv=venv)
    missing = [f for f in STATUS_FLAGS if f not in out]
    if missing:
        raise SandboxUnavailable(f"privileges not dropped ({', '.join(missing)} absent): {out[:300]}")
