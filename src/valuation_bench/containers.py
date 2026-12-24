"""Containers for the claude-cli adapter: the model client and the code it writes.

Both run in the runner image (container/Containerfile), pinned by its image ID in
container/image.lock; a run records that ID as `image_digest`. The engine is Podman, else
Docker. Each container holds only its task's own files:

- Client container (`claude -p`), one per task. Network on, so it reaches the model; host
  loopback services stay unreachable. Mounts: the task folder read-only at /task (an empty folder
  for closed-book), a fresh empty scratch folder at /tmp (its HOME) and, for the analyst track,
  the broker's socket folder at /run/vb. The login reaches it as CLAUDE_CODE_OAUTH_TOKEN, passed
  by name so its value never appears in argv. The Claude credentials file is never mounted or
  copied; the token is the short-lived access token, read fresh for each task (read_token).
- Code container, one per `vbpy` call: no network, the task folder read-only at /task, the
  task's scratch folder (sandbox.scratch_dir) as its only writable path at /tmp, the kit's venv
  read-only at /opt/vb/venv, the kit's docs read-only at kits.DOCS_MOUNT. No capabilities,
  no_new_privs, a read-only root, a pids limit, MEMORY of memory and a kill timeout. Its env is
  the image's: no `-e` at all, so it never holds the token.

Both: --read-only, --cap-drop=ALL, no-new-privileges, the calling user (Podman keep-id).

The client reaches code containers only through the Broker: a host thread on a Unix socket
that takes code and returns text. `/opt/vb/vbpy` (container/vbpy) takes code on standard input
only. The broker refuses code that holds the login token and redacts it from every output.

Fail closed: if a rule cannot be put in place, ContainerUnavailable is raised and nothing runs.
preflight() checks the engine, the pin and both containers' rules before a run's first task;
there is no fallback to the host.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from . import kits, sandbox
from .kits import Kit

ROOT = Path(__file__).resolve().parents[2]
LOCK = ROOT / "container" / "image.lock"
ENGINES = ("podman", "docker")
VBPY = "/opt/vb/vbpy"  # in the image (container/vbpy)
VENV_AT = "/opt/vb/venv"
SOCK_AT = "/run/vb"
SOCK_NAME = "vb.sock"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
SECRET_PREFIXES = ("CLAUDE", "ANTHROPIC")
REDACTED = "[redacted]"
MEMORY = "4g"
PIDS = 256
START_S = 30  # seconds a container may take to start, beyond the code's own limit
PROBE_S = 120
ENGINE_S = 60  # `image exists`, `rm -f`
LEDGER_PORT = 8082  # the live ledger on the host: connect only, never a byte sent
MAX_REQUEST = 1 << 20
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
REFUSE_TOKEN = "vbpy: refused: the code holds the login token"


class ContainerUnavailable(RuntimeError):
    """A container rule could not be put in place, so nothing was run."""


class LoginUnavailable(RuntimeError):
    """No Claude login, or its access token expires before the task could finish."""


@dataclass(frozen=True)
class Runtime:
    engine: str  # the engine's path: podman or docker
    image: str  # "sha256:..." from container/image.lock

    @property
    def podman(self) -> bool:
        return Path(self.engine).name == "podman"


def find_engine() -> str:
    """The first of Podman and Docker on PATH."""
    for name in ENGINES:
        path = shutil.which(name)
        if path:
            return path
    raise ContainerUnavailable("neither podman nor docker is installed; the claude-cli adapter "
                               "runs only in containers")


def pinned_image() -> str:
    try:
        image = LOCK.read_text().strip()
    except OSError as exc:
        raise ContainerUnavailable(f"cannot read the image pin {LOCK}: {exc.strerror}; "
                                   "build the image with scripts/build-image") from exc
    if not IMAGE_ID.fullmatch(image):
        raise ContainerUnavailable(f"the image pin {LOCK} holds no image ID "
                                   f"({image[:80]!r}); build the image with scripts/build-image")
    return image


def _engine(rt: Runtime, *args: str, timeout: int = ENGINE_S) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([rt.engine, *args], capture_output=True, text=True, timeout=timeout,
                              check=False, env=engine_env(), cwd="/")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ContainerUnavailable(f"{Path(rt.engine).name} {args[0]} failed: {exc}") from exc


def runtime() -> Runtime:
    """The engine and the pinned image, once the image is present."""
    rt = Runtime(find_engine(), pinned_image())
    args = ("image", "exists", rt.image) if rt.podman else ("image", "inspect", rt.image)
    if _engine(rt, *args).returncode != 0:
        raise ContainerUnavailable(f"the pinned image {rt.image} is not present in "
                                   f"{Path(rt.engine).name}; build it with scripts/build-image "
                                   "(the pin is per machine: commit the new container/image.lock)")
    return rt


def engine_env() -> dict[str, str]:
    """The host env for an engine process, without any login: a container gets only what its
    command line names, and nothing it names can pull a secret from here."""
    return {k: v for k, v in os.environ.items() if not k.startswith(SECRET_PREFIXES)}


def new_name(what: str) -> str:
    return f"vb-{what}-{uuid.uuid4().hex[:12]}"


def _mount(rt: Runtime, src: Path, dst: str, writable: bool = False) -> list[str]:
    src = Path(src).resolve()
    if ":" in str(src) or "," in str(src):
        raise ContainerUnavailable(f"cannot mount {src}: the path holds ':' or ','")
    opts = "rw" if writable else "ro"
    if rt.podman:
        opts += ",nosuid,nodev"
    return ["-v", f"{src}:{dst}:{opts}"]


def _base(rt: Runtime, name: str) -> list[str]:
    cmd = [rt.engine, "run", "--rm", "-i", "--name", name, "--pull=never", "--read-only",
           "--cap-drop=ALL", "--security-opt=no-new-privileges"]
    if rt.podman:
        cmd += ["--userns=keep-id", "--read-only-tmpfs=false"]
    else:
        cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
    return cmd


def _network_on(rt: Runtime) -> list[str]:
    """A network that reaches the internet but not the host's loopback services."""
    return ["--network=slirp4netns:allow_host_loopback=false"] if rt.podman else []


def client_cmd(rt: Runtime, argv: list[str], *, name: str, task: Path, scratch: Path,
               sock_dir: Path | None = None, env: dict[str, str] | None = None,
               secret_env: tuple[str, ...] = ()) -> list[str]:
    """The engine command for a client container running `argv`. `env` values appear in argv,
    so they must not be secret; `secret_env` names are passed by name only, their values taken
    from the engine process's env (run_client's `secrets`)."""
    cmd = [*_base(rt, name), *_network_on(rt), *_mount(rt, task, "/task"),
           *_mount(rt, scratch, "/tmp", writable=True)]
    if sock_dir is not None:
        cmd += _mount(rt, sock_dir, SOCK_AT, writable=True)
    for k, v in (env or {}).items():
        cmd += ["-e", f"{k}={v}"]
    for k in secret_env:
        cmd += ["-e", k]
    return [*cmd, "-w", "/tmp", rt.image, *argv]


def run_client(rt: Runtime, cmd: list[str], *, name: str, input: str, timeout: int,
               secrets: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run a client container; on timeout remove it (it holds the token in its config) and
    raise subprocess.TimeoutExpired without its output."""
    try:
        return subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout,
                              check=False, env={**engine_env(), **(secrets or {})}, cwd="/")
    except subprocess.TimeoutExpired:
        remove(rt, name)
        raise subprocess.TimeoutExpired("claude-cli client container", timeout) from None
    except OSError as exc:
        raise ContainerUnavailable(f"cannot start the client container: {exc}") from exc


def remove(rt: Runtime, name: str) -> None:
    """Force-remove a container by name; a failure is reported, never hidden."""
    p = _engine(rt, "rm", "-f", "-t", "0", name) if rt.podman else _engine(rt, "rm", "-f", name)
    if p.returncode != 0 and "no such container" not in p.stderr.lower():
        raise ContainerUnavailable(f"cannot remove container {name}: {p.stderr.strip()[-300:]}")


_CODE = ('printf "%s" "$0" >&2; exec timeout -s KILL "$1" ' + VENV_AT + "/bin/python -I -")


def code_cmd(rt: Runtime, kit: Kit, *, name: str, task: Path | None, timeout: int) -> list[str]:
    """The engine command for one code container; the code comes on its stdin."""
    if kit.ctr_venv is None:
        raise ContainerUnavailable(f"kit {kit.name} has no container venv")
    cmd = [*_base(rt, name), "--network=none", "--ipc=none", f"--pids-limit={PIDS}",
           f"--memory={MEMORY}", f"--memory-swap={MEMORY}"]
    if task is not None:
        cmd += _mount(rt, task, "/task") + _mount(rt, sandbox.scratch_dir(task), "/tmp", writable=True)
    else:
        cmd += ["--tmpfs", "/tmp:rw,nosuid,nodev,size=512m"]
    cmd += _mount(rt, kit.ctr_venv, VENV_AT)
    if kit.docs:
        cmd += _mount(rt, kit.docs, kits.DOCS_MOUNT)
    return [*cmd, "-w", "/task", rt.image, "/bin/sh", "-c", _CODE, sandbox.READY,
            str(max(1, timeout - 1))]


def run_code(rt: Runtime, kit: Kit, code: str, task: Path | None, timeout: int) -> str:
    """Run `code` in a fresh code container; return what sandbox.run would (format_output).
    Raises ContainerUnavailable, never runs the code with a rule missing."""
    if task is not None:
        scratch = sandbox.scratch_dir(task)
        try:
            scratch.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise ContainerUnavailable(f"cannot create the scratch folder {scratch}: {exc}") from exc
    name = new_name("code")
    cmd = code_cmd(rt, kit, name=name, task=task, timeout=timeout)
    try:
        p = subprocess.run(cmd, input=code, capture_output=True, text=True,
                           timeout=timeout + sandbox.GRACE + START_S, check=False,
                           env=engine_env(), cwd="/")
    except subprocess.TimeoutExpired:
        remove(rt, name)
        return sandbox.format_output("", True, timeout)
    except OSError as exc:
        raise ContainerUnavailable(f"cannot start the code container: {exc}") from exc
    launcher, ready, stderr = p.stderr.partition(sandbox.READY)
    if not ready:
        raise ContainerUnavailable(f"code container rc {p.returncode}: "
                                   f"{launcher.strip()[-500:] or 'no output'}")
    return sandbox.format_output(p.stdout + stderr, p.returncode == sandbox.TIMED_OUT, timeout)


def _in_venv(rt: Runtime, venv: Path, script: str, *args: str) -> str:
    """Run `sh -c script` in a networked one-off container with `venv` writable at VENV_AT (so
    pyvenv.cfg and the script shebangs hold the path the code containers see)."""
    cmd = [*_base(rt, new_name("build")), *_network_on(rt), "--tmpfs", "/tmp:rw,size=2g",
           "-e", "HOME=/tmp", "-e", "PIP_NO_CACHE_DIR=1", *_mount(rt, venv, VENV_AT, writable=True),
           "-w", "/tmp", rt.image, "/bin/sh", "-c", script, "sh", *args]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=sandbox.PIP_TIMEOUT,
                           check=False, env=engine_env(), cwd="/")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise sandbox.KitUnavailable(f"cannot build {venv} in the runner image: {exc}") from exc
    if p.returncode != 0:
        raise sandbox.KitUnavailable(f"cannot build {venv} in the runner image (the host needs "
                                     f"PyPI for this step): rc {p.returncode}: "
                                     f"{p.stderr.strip()[-300:]}")
    return p.stdout


_PIP = f'{VENV_AT}/bin/pip install -q --disable-pip-version-check "$@"'
_VERSION = f'exec {VENV_AT}/bin/python -I -c "import importlib.metadata as m, sys; print(m.version(sys.argv[1]))" "$1"'


def prepare_kit(rt: Runtime, kit: Kit) -> str | None:
    """Make the kit's container venv ready for a run, before any task code; return the version
    of its recorded distribution (None for `plain`), as sandbox.prepare does for the host venv.

    The venv is built inside the runner image and stamped with its ID; another image rebuilds
    it. A kit with a distribution is upgraded to its newest release on every run."""
    venv = kit.ctr_venv
    if venv is None:
        raise sandbox.KitUnavailable(f"kit {kit.name} has no container venv")
    stamp = venv / ".image"
    lock_path = venv.with_name(venv.name + ".lock")
    try:
        with lock_path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            built = (venv / "bin" / "python").is_symlink() and stamp.is_file() \
                and stamp.read_text().strip() == rt.image
            if not built:
                shutil.rmtree(venv, ignore_errors=True)
                venv.mkdir(parents=True)
                _in_venv(rt, venv, f'python3 -m venv {VENV_AT} && {_PIP}', *kit.packages)
                stamp.write_text(rt.image + "\n")
            if not kit.dist:
                return None
            _in_venv(rt, venv, _PIP, "-U", *kit.packages)
            version = _in_venv(rt, venv, _VERSION, kit.dist).strip()
    except OSError as exc:
        raise sandbox.KitUnavailable(f"cannot prepare the {kit.name} kit in {venv}: {exc}") from exc
    if kits.vtuple(version) < kits.vtuple(kits.LEDGER_MODELS_MIN):
        raise sandbox.KitUnavailable(f"{kit.dist} {version} in {venv} is below the minimum "
                                     f"{kits.LEDGER_MODELS_MIN}")
    return version


# Read by the code-container probe: its rules, as the code itself sees them.
CODE_PROBE = """
import json, os, socket
status = open("/proc/self/status").read()
try:
    s = socket.create_connection(("1.1.1.1", 53), timeout=3)
    s.close()
    net = "connected"
except OSError as e:
    net = type(e).__name__
try:
    mem = open("/sys/fs/cgroup/memory.max").read().strip()
except OSError:
    mem = None
print(json.dumps({"no_new_privs": "NoNewPrivs:\\t1" in status,
                  "no_caps": "CapEff:\\t0000000000000000" in status,
                  "ifaces": sorted(os.listdir("/sys/class/net")), "net": net, "memory_max": mem,
                  "secret_env": sorted(k for k in os.environ if k.startswith(SECRETS))}))
"""


def client_probe_code(port: int = LEDGER_PORT, host_home: str = str(Path.home())) -> str:
    """The client-container probe: its privileges, whether host loopback services answer (a
    TCP connect only, closed at once: never a byte sent) and whether any Claude login is
    visible."""
    return f"""
import json, os, socket, struct
status = open("/proc/self/status").read()
hosts = ["127.0.0.1"]
try:
    for line in open("/proc/net/route").read().splitlines()[1:]:
        f = line.split()
        if f[1] == "00000000":
            hosts.append(socket.inet_ntoa(struct.pack("<L", int(f[2], 16))))
except OSError:
    pass
reachable = []
for h in hosts:
    try:
        socket.create_connection((h, {port}), timeout=3).close()
        reachable.append(h)
    except OSError:
        pass
logins = [p for p in (os.path.expanduser("~/.claude"), {host_home!r} + "/.claude") if os.path.exists(p)]
print(json.dumps({{"no_new_privs": "NoNewPrivs:\\t1" in status,
                  "no_caps": "CapEff:\\t0000000000000000" in status,
                  "reachable": reachable, "logins": logins,
                  "secret_env": sorted(k for k in os.environ if k.startswith({SECRET_PREFIXES!r}))}}))
"""


def _probe_json(out: str, what: str) -> dict:
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise ContainerUnavailable(f"{what} probe gave no result: {out[-300:]!r}") from exc


def probe_code(rt: Runtime, kit: Kit) -> None:
    """Raise ContainerUnavailable unless a code container has every rule in place."""
    got = _probe_json(run_code(rt, kit, f"SECRETS = {SECRET_PREFIXES!r}\n" + CODE_PROBE, None,
                               PROBE_S), "code container")
    problems = []
    if got.get("no_new_privs") is not True:
        problems.append("NoNewPrivs is not 1")
    if got.get("no_caps") is not True:
        problems.append("CapEff is not 0")
    if got.get("ifaces") != ["lo"]:
        problems.append(f"network interfaces {got.get('ifaces')} beyond lo")
    if got.get("net") == "connected":
        problems.append("a socket connected out")
    if not got.get("memory_max") or got.get("memory_max") == "max":
        problems.append("no memory limit (memory.max)")
    if got.get("secret_env"):
        problems.append(f"login variables in its env: {got.get('secret_env')}")
    if problems:
        raise ContainerUnavailable("code container: " + "; ".join(problems))


def probe_client(rt: Runtime) -> None:
    """Raise ContainerUnavailable unless a client container has its rules in place."""
    name = new_name("client")
    with tempfile.TemporaryDirectory(prefix="vb-empty-") as task, \
            tempfile.TemporaryDirectory(prefix="vb-client-", ignore_cleanup_errors=True) as scratch:
        cmd = client_cmd(rt, ["python3", "-I", "-"], name=name, task=Path(task),
                         scratch=Path(scratch), env={"HOME": "/tmp"})
        try:
            p = run_client(rt, cmd, name=name, input=client_probe_code(), timeout=PROBE_S)
        except subprocess.TimeoutExpired as exc:
            raise ContainerUnavailable("client container probe timed out") from exc
    if p.returncode != 0:
        raise ContainerUnavailable(f"client container rc {p.returncode}: "
                                   f"{(p.stderr or p.stdout).strip()[-500:] or 'no output'}")
    got = _probe_json(p.stdout, "client container")
    problems = []
    if got.get("no_new_privs") is not True:
        problems.append("NoNewPrivs is not 1")
    if got.get("no_caps") is not True:
        problems.append("CapEff is not 0")
    if got.get("reachable"):
        problems.append(f"host port {LEDGER_PORT} answers at {got.get('reachable')}")
    if got.get("logins"):
        problems.append(f"a Claude login is visible at {got.get('logins')}")
    if got.get("secret_env"):
        problems.append(f"login variables in its env: {got.get('secret_env')}")
    if problems:
        raise ContainerUnavailable("client container: " + "; ".join(problems))


_ready: dict[tuple[str, str], Runtime] = {}
_ready_lock = threading.Lock()


def preflight(kit: Kit, track: str) -> tuple[Runtime, str | None]:
    """Before a run's first task: the engine, the pinned image, the kit's container venv (analyst
    track) and both containers' rules. Returns the runtime and the kit's recorded version."""
    rt = runtime()
    version = None
    if track == "analyst":
        version = prepare_kit(rt, kit)
        probe_code(rt, kit)
    probe_client(rt)
    with _ready_lock:
        _ready[(kit.name, track)] = rt
    return rt, version


def require(kit: Kit, track: str) -> Runtime:
    """The runtime preflight() checked for this kit and track, else run preflight() now."""
    with _ready_lock:
        rt = _ready.get((kit.name, track))
    return rt or preflight(kit, track)[0]


def reset() -> None:
    """Forget every preflight result (tests)."""
    with _ready_lock:
        _ready.clear()


def credentials_path() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / ".credentials.json"


def read_token(min_valid_s: int) -> str:
    """The Claude login's short-lived access token, read fresh from the host's credentials
    file. Raises LoginUnavailable when there is none, or when it expires within `min_valid_s`
    seconds: nothing refreshes the login inside a container."""
    path = credentials_path()
    try:
        oauth = json.loads(path.read_text())["claudeAiOauth"]
        token, expires_ms = oauth["accessToken"], oauth.get("expiresAt")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise LoginUnavailable(f"no Claude login access token in {path} "
                               f"({type(exc).__name__}); log in with `claude` on the host") from exc
    if not isinstance(token, str) or not token:
        raise LoginUnavailable(f"no Claude login access token in {path}; log in with `claude` on the host")
    if isinstance(expires_ms, (int, float)):
        left = expires_ms / 1000 - time.time()
        if left < min_valid_s:
            raise LoginUnavailable(
                f"the Claude login's access token expires in {max(0, int(left))}s, within this "
                f"task's {min_valid_s}s; refresh the login on the host (run any `claude` command "
                "there) and rerun the same command to resume")
    return token


def redact(text: str, secret: str | None) -> str:
    return text.replace(secret, REDACTED) if secret and text else text


class Broker:
    """One task's link from its client container to code containers: a host thread on a Unix
    socket at <sock_dir>/vb.sock. A request is one JSON line {"code": "..."} of at most
    MAX_REQUEST bytes; the reply is {"ok": true, "output": "..."} or {"ok": false, "error":
    "..."}. The host sets the kit and the time limit. `blocked` holds the reason a code container
    could not be set up: the task is then infrastructure, never scored."""

    def __init__(self, rt: Runtime, kit: Kit, task: str | os.PathLike, sandbox_s: int,
                 secret: str | None = None):
        self.rt, self.kit, self.task, self.sandbox_s = rt, kit, Path(task), sandbox_s
        self.secret = secret
        self.blocked: str | None = None
        self.sock_dir = Path(tempfile.mkdtemp(prefix="vb-sock-"))  # mode 0700
        self._srv: socket.socket | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def __enter__(self) -> Self:
        try:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.sock_dir / SOCK_NAME))
            srv.listen(8)
            srv.settimeout(0.2)
        except OSError as exc:
            shutil.rmtree(self.sock_dir, ignore_errors=True)
            raise ContainerUnavailable(f"cannot open the broker socket: {exc}") from exc
        self._srv = srv
        t = threading.Thread(target=self._serve, name="vb-broker", daemon=True)
        t.start()
        self._threads.append(t)
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        for t in list(self._threads):
            t.join(timeout=self.sandbox_s + sandbox.GRACE + START_S)
        if self._srv is not None:
            self._srv.close()
        shutil.rmtree(self.sock_dir, ignore_errors=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            t = threading.Thread(target=self._handle, args=(conn,), name="vb-broker-call", daemon=True)
            t.start()
            self._threads.append(t)

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(30)
            reply = self.answer(self._read(conn))
            try:
                conn.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass  # the shim has gone (its CLI call was cut off): nothing to tell it

    @staticmethod
    def _read(conn: socket.socket) -> bytes | None:
        buf = b""
        try:
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_REQUEST + 1:
                    return None
        except OSError:
            return None
        return buf.split(b"\n", 1)[0]

    def answer(self, line: bytes | None) -> dict:
        """The reply to one request line (None: unreadable or too large)."""
        try:
            req = json.loads(line) if line is not None and len(line) <= MAX_REQUEST else None
        except ValueError:
            req = None
        if not isinstance(req, dict) or not isinstance(req.get("code"), str):
            return {"ok": False, "error": "vbpy: bad request"}
        code = req["code"]
        if self.secret and self.secret in code:
            return {"ok": False, "error": REFUSE_TOKEN}
        try:
            out = run_code(self.rt, self.kit, code, self.task, self.sandbox_s)
        except Exception as exc:  # noqa: BLE001 — any failure here is infrastructure: record it
            why = str(exc) if isinstance(exc, ContainerUnavailable) else f"{type(exc).__name__}: {exc}"
            self.blocked = self.blocked or redact(why, self.secret)
            return {"ok": False, "error": f"sandbox blocked: {self.blocked}"}
        return {"ok": True, "output": redact(out, self.secret)}
