"""The analyst track's Python sandbox: numpy only, no network, time-limited.

`vbpy` (scripts/vbpy) runs code with the sandbox interpreter inside a
network-less namespace (`unshare -n`). The sandbox venv holds numpy and
nothing else, so finance libraries (QuantLib etc.) are unavailable by
construction.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SANDBOX = Path(os.environ.get("VB_SANDBOX", ROOT / ".sandbox"))


def ensure() -> Path:
    py = SANDBOX / "bin" / "python"
    if not py.exists():
        subprocess.run([sys.executable, "-m", "venv", str(SANDBOX)], check=True)
        subprocess.run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", "numpy"],
                       check=True)
    return py


def run(code: str, timeout: int = 60, cwd: str | None = None) -> str:
    """Run `code` in `cwd` (the task's data files; default $VB_WORKDIR); return stdout/stderr, never raising."""
    cwd = cwd or os.environ.get("VB_WORKDIR") or None
    py = ensure()
    cmd = ["sudo", "-n", "unshare", "-n", "--", "setpriv", f"--reuid={os.getuid()}",
           f"--regid={os.getgid()}", "--init-groups", str(py), "-I", "-"]
    try:
        p = subprocess.run(cmd, input=code, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd)
        out = (p.stdout + p.stderr)[-8000:]
        return out if out.strip() else "(no output)"
    except subprocess.TimeoutExpired:
        return f"(timed out after {timeout}s)"
