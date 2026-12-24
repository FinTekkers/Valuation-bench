"""The analyst track's Python sandbox: the run's kit only, time-limited, and walled off from the host.

Each call is limited to 60 seconds unless the caller passes its own `timeout` or (for `vbpy`)
$VB_SANDBOX_S holds the task's limit.

`vbpy` (scripts/vbpy) and the API adapters run task code through run(). The code runs with the
kit's venv interpreter (kits.py: numpy only for `plain`, plus fintekkers-ledger-models for
`ledger-models`; finance libraries such as QuantLib are unavailable by construction) under these
rules, the same for every kit, set up by sandbox_init.py:

- Files: it sees only its own task folder (read-only, as the working directory /task), the
  chosen venv and the system Python under /usr, plus the kit's docs read-only at
  kits.DOCS_MOUNT when it has any. The repo, $HOME, answers and other tasks' folders do not
  exist inside the sandbox.
- Scratch: /tmp is the only writable place. With a task folder it is that task's own scratch
  folder, kept across the task's calls (clear_scratch() removes it); without one it is a fresh
  tmpfs per call.
- Network: a new network namespace with only `lo`, so no connection and no DNS.
- Processes: a new PID namespace with its own /proc; host processes are not visible.
- Privileges: it runs as the calling user with no_new_privs, no capabilities and no
  supplementary groups; every mount is nosuid, so `sudo` fails.

Fail closed: if any rule cannot be put in place, run() raises SandboxUnavailable and the code
never runs. The venv must be built from the system Python under /usr.

prepare() runs once per run on the host, before any task code: it upgrades the ledger-models
kit's venv to the newest release (this needs the host's network; the sandbox never has one) and
returns the version it will run.
"""
from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import kits
from .kits import Kit

ROOT = Path(__file__).resolve().parents[2]
SANDBOX = kits.PLAIN.venv
INIT = Path(__file__).resolve().with_name("sandbox_init.py")
READY = "VB-SANDBOX-READY\n"
TIMED_OUT = 137  # `timeout -s KILL` killed the code
GRACE = 5  # seconds the outer subprocess limit allows beyond `timeout`, a backstop only
STATUS_FLAGS = ("NoNewPrivs:\t1", "CapEff:\t0000000000000000")
PIP_TIMEOUT = 900  # seconds for one kit install or upgrade


class SandboxUnavailable(RuntimeError):
    """A sandbox rule could not be put in place, so the code was not run."""


class KitUnavailable(RuntimeError):
    """The kit's venv could not be installed, or holds a version below the declared minimum."""


def _pip(py: Path, *args: str) -> None:
    subprocess.run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", *args],
                   check=True, timeout=PIP_TIMEOUT)


def ensure(kit: Kit = kits.PLAIN) -> Path:
    """The kit venv's python, building the venv first if it is missing."""
    venv = kit.venv
    py = venv / "bin" / "python"
    if not py.exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=120)
        _pip(py, *kit.packages)
    return py


def installed_version(kit: Kit) -> str | None:
    """The version of the kit's recorded distribution in its venv; None for a kit with none."""
    if not kit.dist:
        return None
    code = f"import importlib.metadata as m; print(m.version({kit.dist!r}))"
    p = subprocess.run([str(kit.venv / "bin" / "python"), "-I", "-c", code], capture_output=True,
                       text=True, timeout=60, check=False)
    if p.returncode != 0:
        raise KitUnavailable(f"{kit.dist} is not installed in {kit.venv}: {p.stderr.strip()[-300:]}")
    return p.stdout.strip()


def prepare(kit: Kit) -> str | None:
    """Make the kit's venv ready for a run, on the host and before any task code runs; return
    the version of its recorded distribution (None for `plain`).

    `plain` is left as it is (run() builds it on first use). A kit with a distribution is
    upgraded to the newest release its packages allow, under a lock so that two runs on one
    host never install at once. A failed install, or a version below the minimum, raises
    KitUnavailable: a run never goes ahead on a venv it could not check."""
    if not kit.dist:
        return None
    lock_path = kit.venv.with_name(kit.venv.name + ".lock")
    try:
        with lock_path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            py = ensure(kit)
            _pip(py, "-U", *kit.packages)
            version = installed_version(kit)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise KitUnavailable(f"cannot install the {kit.name} kit into {kit.venv} "
                             f"(the host needs PyPI for this step): {exc}") from exc
    if kits.vtuple(version) < kits.vtuple(kits.LEDGER_MODELS_MIN):
        raise KitUnavailable(f"{kit.dist} {version} in {kit.venv} is below the minimum "
                             f"{kits.LEDGER_MODELS_MIN}")
    return version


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


def run(code: str, timeout: int = DEFAULT_S, cwd: str | None = None, venv: Path | None = None,
        kit: Kit = kits.PLAIN) -> str:
    """Run `code` in the sandbox with `cwd` (the task's data files; default $VB_WORKDIR) as its
    working directory; return stdout/stderr. `kit` gives the venv (unless `venv` names one)
    and the docs mounted at kits.DOCS_MOUNT. Raises SandboxUnavailable, never runs the code
    with a rule missing."""
    timeout = call_limit(timeout)
    cwd = cwd or os.environ.get("VB_WORKDIR") or None
    if venv is None:
        try:
            ensure(kit)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise SandboxUnavailable(f"cannot build the sandbox venv {kit.venv}: {exc}") from exc
        venv = kit.venv
    venv = Path(venv).resolve()
    cmd = ["sudo", "-n", "unshare", "-n", "-p", "-f", "-m", "-i", "-u", "--kill-child", "--",
           "/usr/bin/python3", "-I", str(INIT), "--venv", str(venv), "--uid", str(os.getuid()),
           "--gid", str(os.getgid()), "--timeout", str(max(1, timeout - 1))]
    if kit.docs:
        cmd += ["--docs", str(kit.docs.resolve()), "--docs-at", kits.DOCS_MOUNT]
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
            return format_output("", True, timeout)
        except OSError as exc:
            raise SandboxUnavailable(f"cannot start the sandbox: {exc}") from exc
    launcher, ready, stderr = p.stderr.partition(READY)
    if not ready:
        raise SandboxUnavailable(f"rc {p.returncode}: {launcher.strip()[-500:] or 'no output'}")
    return format_output(p.stdout + stderr, p.returncode == TIMED_OUT, timeout)


def format_output(out: str, timed_out: bool, timeout: int) -> str:
    """What one sandbox call returns to the model, the same for the host sandbox and the code
    containers (containers.run_code): the last 8000 characters of stdout and stderr."""
    if timed_out:
        return f"(timed out after {timeout}s)"
    out = out[-8000:]
    return out if out.strip() else "(no output)"


def check(venv: Path | None = None, kit: Kit = kits.PLAIN) -> None:
    """Raise SandboxUnavailable unless code runs with no_new_privs and no capabilities."""
    out = run("print(open('/proc/self/status').read())", timeout=30, venv=venv, kit=kit)
    missing = [f for f in STATUS_FLAGS if f not in out]
    if missing:
        raise SandboxUnavailable(f"privileges not dropped ({', '.join(missing)} absent): {out[:300]}")
