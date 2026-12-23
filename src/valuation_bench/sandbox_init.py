"""Root-side sandbox launcher: build an empty root, drop every privilege, run the task code.

sandbox.run() starts this script as root inside fresh network, PID, mount, IPC and UTS
namespaces (`sudo -n unshare -n -p -f -m -i -u --kill-child`). It is run as a script with
`python3 -I`, never imported, and uses the standard library only. Inside the new root:

    /task         the task folder, read-only (an empty folder when there is none)
    <venv>        the chosen venv, read-only, at its own absolute path
    <docs-at>     the kit's docs folder, read-only, when the kit has one (--docs, --docs-at)
    /usr          the system Python and tools, read-only (plus the merged-usr /bin, /lib links)
    /tmp          the only writable place: the task's scratch folder, or a fresh tmpfs
    /dev          null, zero, random and urandom only
    /proc         a new proc for the new PID namespace

Nothing else exists: no repo, no $HOME, no answers, no /etc, no /sys. Every mount is nosuid
and nodev. The code then runs as the calling user under setpriv with no_new_privs set, no
capabilities and no supplementary groups.

Fail closed: any failed step prints the reason and exits READY_FAIL before the code starts.
The READY line on stderr is written only after every rule is in place.

This file runs as root and lives in the (user-writable) worktree. That adds no escalation while
the sudo rule already lets this user run `unshare` as root. If the sudo rule is ever narrowed
to this one script, the script must be root-owned and outside the worktree.
"""
from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

READY = "VB-SANDBOX-READY"
READY_FAIL = 97
DEVICES = ("null", "zero", "random", "urandom")
# Merged-usr top-level links (Ubuntu 24.04): recreated when the host has them.
USR_LINKS = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
RESERVED = ("/tmp", "/task", "/proc", "/dev", "/usr")


class SetupError(Exception):
    pass


def _mount(*args: str) -> None:
    p = subprocess.run(["/usr/bin/mount", *args], capture_output=True, text=True, check=False,
                       timeout=10)
    if p.returncode != 0:
        raise SetupError(f"mount {' '.join(args)}: {p.stderr.strip()}")


def _bind(src: str, dst: Path, writable: bool = False) -> None:
    _mount("--bind", src, str(dst))
    _mount("-o", f"remount,bind,{'rw' if writable else 'ro'},nosuid,nodev", str(dst))


def _real_dir(path: str, what: str, uid: int | None = None) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SetupError(f"{what} {path}: {exc.strerror}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise SetupError(f"{what} {path} is not a directory")
    if uid is not None and st.st_uid != uid:
        raise SetupError(f"{what} {path} is not owned by uid {uid}")


def _check_venv(venv: str) -> None:
    if not os.path.isabs(venv) or any(venv == r or venv.startswith(r + "/") for r in RESERVED):
        raise SetupError(f"venv {venv} must be an absolute path outside {', '.join(RESERVED)}")
    _real_dir(venv, "venv")
    cfg = Path(venv) / "pyvenv.cfg"
    home = None
    try:
        for line in cfg.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "home":
                home = value.strip()
    except OSError as exc:
        raise SetupError(f"venv {venv}: cannot read pyvenv.cfg: {exc.strerror}") from exc
    if not home or not os.path.realpath(home).startswith("/usr/"):
        raise SetupError(f"venv {venv}: its base Python ({home}) must be the system Python under /usr")


def _inside(path: str, other: str) -> bool:
    return path == other or path.startswith(other.rstrip("/") + "/")


def _check_docs(docs: str, docs_at: str | None, venv: str) -> None:
    _real_dir(docs, "docs folder")
    if (not docs_at or not os.path.isabs(docs_at) or os.path.normpath(docs_at) != docs_at
            or docs_at == "/" or any(_inside(docs_at, r) or _inside(r, docs_at) for r in RESERVED)
            or _inside(docs_at, venv) or _inside(venv, docs_at)):
        raise SetupError(f"docs path {docs_at} must be a normalised absolute path apart from the "
                         f"venv and {', '.join(RESERVED)}")


def build(root: str, task: str | None, scratch: str | None, venv: str, uid: int,
          docs: str | None = None, docs_at: str | None = None) -> None:
    """Mount the new root at `root` and pivot into it."""
    _real_dir(root, "root", uid)
    if task:
        _real_dir(task, "task folder")
    if scratch:
        _real_dir(scratch, "scratch folder", uid)
    _check_venv(venv)
    if docs:
        _check_docs(docs, docs_at, venv)
    r = Path(root)
    _mount("-t", "tmpfs", "-o", "mode=0755,size=16m,nosuid,nodev", "tmpfs", root)
    for name in USR_LINKS:
        host = Path("/") / name
        if host.is_symlink():
            os.symlink(os.readlink(host), r / name)
        elif host.exists():
            raise SetupError(f"/{name} is not a link into /usr; only merged-usr hosts are supported")
    for d in ("usr", "task", "tmp", "dev", "proc", ".old"):
        (r / d).mkdir(mode=0o755)
    _bind("/usr", r / "usr")
    (r / venv.lstrip("/")).mkdir(parents=True, mode=0o755)
    _bind(venv, r / venv.lstrip("/"))
    if docs and docs_at:
        (r / docs_at.lstrip("/")).mkdir(parents=True, mode=0o755)
        _bind(docs, r / docs_at.lstrip("/"))
    if task:
        _bind(task, r / "task")
    if scratch:
        _bind(scratch, r / "tmp", writable=True)
    else:
        _mount("-t", "tmpfs", "-o", "mode=1777,size=256m,nosuid,nodev", "tmpfs", str(r / "tmp"))
    for dev in DEVICES:
        (r / "dev" / dev).touch(mode=0o666)
        _mount("--bind", f"/dev/{dev}", str(r / "dev" / dev))
    _mount("-t", "proc", "-o", "nosuid,nodev,noexec", "proc", str(r / "proc"))
    p = subprocess.run(["/usr/sbin/pivot_root", root, str(r / ".old")], capture_output=True,
                       text=True, check=False, timeout=10)
    if p.returncode != 0:
        raise SetupError(f"pivot_root: {p.stderr.strip()}")
    os.chdir("/")
    p = subprocess.run(["/usr/bin/umount", "-l", "/.old"], capture_output=True, text=True,
                       check=False, timeout=10)
    if p.returncode != 0:
        raise SetupError(f"umount old root: {p.stderr.strip()}")
    os.rmdir("/.old")
    _mount("-o", "remount,ro,nosuid,nodev", "/")


def main(argv: list[str]) -> NoReturn:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--task")
    ap.add_argument("--scratch")
    ap.add_argument("--venv", required=True)
    ap.add_argument("--docs")
    ap.add_argument("--docs-at")
    ap.add_argument("--uid", type=int, required=True)
    ap.add_argument("--gid", type=int, required=True)
    ap.add_argument("--timeout", type=int, required=True)
    a = ap.parse_args(argv)
    py = f"{a.venv}/bin/python"
    try:
        if os.getuid() != 0:
            raise SetupError("the launcher must start as root")
        if a.uid == 0 or a.gid == 0:
            raise SetupError("task code must not run as root")
        if a.timeout < 1:
            raise SetupError("timeout must be at least 1 second")
        build(a.root, a.task, a.scratch, a.venv, a.uid, a.docs, a.docs_at)
        for exe in ("/usr/bin/setpriv", "/usr/bin/timeout", py):
            if not os.access(exe, os.X_OK):
                raise SetupError(f"{exe} is missing or not executable inside the sandbox")
        os.chdir("/task")
    except (SetupError, OSError, subprocess.SubprocessError) as exc:
        print(f"sandbox setup failed: {exc}", file=sys.stderr, flush=True)
        os._exit(READY_FAIL)
    env = {"PATH": "/usr/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
    # After exec, `timeout` is PID 1 of the namespace. It does not reap orphaned grandchildren;
    # that is harmless for a run of at most a minute, and the kernel kills every process in the
    # namespace when it exits.
    cmd = ["/usr/bin/setpriv", f"--reuid={a.uid}", f"--regid={a.gid}", "--clear-groups",
           "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all", "--bounding-set=-all", "--",
           "/usr/bin/timeout", "-s", "KILL", str(a.timeout), py, "-I", "-"]
    os.write(2, f"{READY}\n".encode())
    try:
        os.execve(cmd[0], cmd, env)
    except OSError as exc:
        print(f"sandbox setup failed: exec {cmd[0]}: {exc}", file=sys.stderr, flush=True)
        os._exit(READY_FAIL)


if __name__ == "__main__":
    main(sys.argv[1:])
