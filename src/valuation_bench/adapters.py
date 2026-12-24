"""Model adapters: each returns (reply_text, meta) for one rendered prompt.

- claude-cli:<model>   the Claude Code CLI (`claude -p`), e.g. claude-cli:sonnet, run in a client
                       container with the host's Claude login (containers.py). Closed-book: no
                       tools. Tool-use: only the `vbpy` command, whose code runs in code containers.
- anthropic:<model>    Anthropic Messages API (ANTHROPIC_API_KEY), own tool loop.
- openai:<model>       any OpenAI-compatible chat API (OPENAI_BASE_URL, OPENAI_API_KEY), own tool loop.
- muse:<model>         Meta's Muse Code CLI (`muse exec --preset empty`), e.g. muse:muse-spark-1.3.
                       Closed-book only: Muse's own shell sandbox can't run on hosts that block
                       unprivileged user namespaces, and disabling it would allow network access.

Every adapter sees the same prompt (prompt.render) and, for the analyst track, the same
single tool: run Python in the sandbox of the run's kit (kits.py). The kit changes only the
sandbox venv and the tool's wording, never the limits.

Limits (a task may set its own, task["limits"]; cli.run_limits): `timeout` seconds for the whole
run (every adapter: the CLI subprocess, or a deadline across the API tool loop), `max_calls`
tool calls and `sandbox_s` seconds per sandbox call. Defaults: 900 s, 12 calls, 60 s.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from . import containers, kits, sandbox

SYSTEM = ("You are being evaluated on financial valuation. Answer precisely. "
          "Always finish with the required fenced json answers block.")
TOOL_DESC = kits.PLAIN.tool_desc
VBPY = Path(__file__).resolve().parents[2] / "scripts" / "vbpy"  # the host's vbpy (host sandbox)
# The claude-cli prompt's tool note: today's wording, with the client container's vbpy path.
CLI_TOOL_NOTE = ("\n\nTo run Python, use the Bash tool with exactly: `{vbpy} <<'PY'` then your code "
                 "then `PY` on its own line. No other commands are allowed.")
TOKEN_MARGIN_S = 60  # the login must outlive a task's limit by this much before the task starts
MAX_TOOL_TURNS = 12
SANDBOX_S = 60
LIMIT_MARKERS = ("hit your session limit", "usage limit", "rate limit", "limit reached")


class InfraError(RuntimeError):
    """The call failed for a reason that is not the model's answer: never score it."""


class NoAnswer(RuntimeError):
    """The model failed to produce an answer (e.g. ran past its output-token cap): a model result."""


NO_ANSWER_MARKERS = ("output token maximum",)


class LimitHit(InfraError):
    """The account's usage limit: stop the run and resume later."""


class LoginExpired(InfraError):
    """The Claude login is missing or expires before the task could finish: stop the run, refresh
    the login on the host and resume later."""


class Unprepared(RuntimeError):
    """The run's sandbox could not be made ready: the run stops before its first task."""


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def tool_desc(kit: str = kits.DEFAULT) -> str:
    return kits.get(kit).tool_desc


def prepare(adapter: str, kit: str, track: str) -> dict:
    """Make the adapter's sandbox ready before a run's first task; return what the run records
    beside `kit` (`ledger_models_version`, and `image_digest` for claude-cli). Raises Unprepared.

    claude-cli runs only in containers (containers.preflight); the other adapters use the host
    sandbox (sandbox.prepare). The closed-book track has no sandbox, but claude-cli's client
    still runs in its container."""
    k = kits.get(kit)
    try:
        if adapter.partition(":")[0] == "claude-cli":
            rt, version = containers.preflight(k, track)
            return {"ledger_models_version": version, "image_digest": rt.image}
        return {"ledger_models_version": sandbox.prepare(k) if track == "analyst" else None}
    except containers.ContainerUnavailable as exc:
        raise Unprepared(f"containers: {exc}") from exc
    except sandbox.KitUnavailable as exc:
        raise Unprepared(f"kit {kit}: {exc}") from exc


def run(adapter: str, prompt: str, track: str, timeout: int = 900, effort: str | None = None,
        workdir: str | None = None, max_calls: int = MAX_TOOL_TURNS,
        sandbox_s: int = SANDBOX_S, kit: str = kits.DEFAULT) -> tuple[str, dict]:
    """`effort` is the reasoning level (None = the provider's default); it is recorded per run.
    A run past `timeout` seconds raises subprocess.TimeoutExpired, whichever the adapter.
    `kit` names the analyst track's sandbox kit (kits.KITS)."""
    kits.get(kit)  # an unknown kit fails before any model call
    kind, _, model = adapter.partition(":")
    if effort and kind not in ("claude-cli", "muse"):
        raise ValueError(f"--effort is supported for claude-cli and muse adapters, not {kind}")
    if kind == "muse":
        return _muse(model, prompt, track, timeout, effort)
    if kind not in ("claude-cli", "anthropic", "openai"):
        raise ValueError(f"unknown adapter {adapter!r}")
    # The task's sandbox scratch lasts across its tool calls and is removed after the last one.
    # A task with no data files gets an empty folder, so it has a scratch folder too.
    own = track == "analyst" and not workdir
    if own:
        workdir = tempfile.mkdtemp(prefix="vb-task-")
    try:
        if kind == "claude-cli":
            return _claude_cli(model, prompt, track, timeout, effort, workdir, max_calls, sandbox_s, kit)
        if kind == "anthropic":
            return _anthropic(model, prompt, track, workdir, timeout, max_calls, sandbox_s, kit)
        return _openai(model, prompt, track, workdir, timeout, max_calls, sandbox_s, kit)
    finally:
        sandbox.clear_scratch(workdir)
        if own:
            shutil.rmtree(workdir, ignore_errors=True)


class Deadline:
    """The run's wall-clock limit for the API adapters' own tool loops."""

    def __init__(self, seconds: int, what: str):
        self.seconds, self.what, self.end = seconds, what, time.monotonic() + seconds

    def left(self) -> float:
        """Seconds left; raises subprocess.TimeoutExpired once none are."""
        left = self.end - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(self.what, self.seconds)
        return left

    def post(self, url: str, headers: dict, body: dict) -> dict:
        """_post with the time left (at most 600 s); a request cut off by the deadline times the run out."""
        try:
            return _post(url, headers, body, min(600, self.left()))
        except OSError as exc:  # urllib's timeouts are OSErrors (TimeoutError, URLError)
            if time.monotonic() >= self.end:
                raise subprocess.TimeoutExpired(self.what, self.seconds) from exc
            raise


def _tool(code: str, workdir: str | None, sandbox_s: int = SANDBOX_S, deadline: Deadline | None = None,
          kit: str = kits.DEFAULT) -> str:
    """One sandboxed tool call; a sandbox that cannot be set up is infrastructure, never graded."""
    if deadline:
        sandbox_s = max(1, min(sandbox_s, int(deadline.left())))
    try:
        return sandbox.run(code, timeout=sandbox_s, cwd=workdir, kit=kits.get(kit))
    except sandbox.SandboxUnavailable as exc:
        raise InfraError(f"sandbox blocked: {exc}") from exc


def _claude_cli(model: str, prompt: str, track: str, timeout: int, effort: str | None = None,
                workdir: str | None = None, max_calls: int = MAX_TOOL_TURNS,
                sandbox_s: int = SANDBOX_S, kit: str = kits.DEFAULT) -> tuple[str, dict]:
    """`claude -p` in a client container; its vbpy calls run in code containers (containers.py).
    Never runs on the host: a container that cannot be set up is infrastructure."""
    k = kits.get(kit)
    try:
        rt = containers.require(k, track)
    except (containers.ContainerUnavailable, sandbox.KitUnavailable) as exc:
        raise InfraError(f"sandbox blocked: {exc}") from exc
    try:  # read fresh for each task; nothing refreshes the login inside a container
        token = containers.read_token(min_valid_s=timeout + TOKEN_MARGIN_S)
    except containers.LoginUnavailable as exc:
        raise LoginExpired(str(exc)) from exc
    argv = ["claude", "-p", "--model", model, "--output-format", "json", "--no-session-persistence",
            "--system-prompt", SYSTEM]
    if effort:
        argv += ["--effort", effort]
    env = {"HOME": "/tmp", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
           "VB_SANDBOX_S": str(sandbox_s)}
    if sandbox_s > SANDBOX_S:  # the CLI's Bash tool stops a command after 120 s by default
        ms = str((sandbox_s + 60) * 1000)
        env.update(BASH_DEFAULT_TIMEOUT_MS=ms, BASH_MAX_TIMEOUT_MS=ms)
    name = containers.new_name("client")
    with contextlib.ExitStack() as stack:
        broker = None
        if track == "closed-book":
            argv += ["--tools", ""]
            task = stack.enter_context(tempfile.TemporaryDirectory(prefix="vb-empty-"))
        else:
            prompt += CLI_TOOL_NOTE.format(vbpy=containers.VBPY)
            argv += ["--tools", "Bash", "--allowedTools", f"Bash({containers.VBPY}:*)",
                     "--max-turns", str(max_calls * 2)]
            task = workdir
            try:
                broker = stack.enter_context(containers.Broker(rt, k, task, sandbox_s, secret=token))
            except containers.ContainerUnavailable as exc:
                raise InfraError(f"sandbox blocked: {exc}") from exc
        scratch = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="vb-client-", ignore_cleanup_errors=True))
        try:
            cmd = containers.client_cmd(rt, argv, name=name, task=Path(task), scratch=Path(scratch),
                                        sock_dir=broker.sock_dir if broker else None, env=env,
                                        secret_env=(containers.TOKEN_ENV,))
            t0 = time.time()
            p = containers.run_client(rt, cmd, name=name, input=prompt, timeout=timeout,
                                      secrets={containers.TOKEN_ENV: token})
        except containers.ContainerUnavailable as exc:
            raise InfraError(containers.redact(f"sandbox blocked: {exc}", token)) from exc
    stdout, stderr = containers.redact(p.stdout, token), containers.redact(p.stderr, token)
    meta = {"seconds": round(time.time() - t0, 1), "returncode": p.returncode}
    if broker and broker.blocked:
        raise InfraError(f"sandbox blocked: {broker.blocked}")
    try:
        out = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise InfraError(f"unparseable CLI output (rc {p.returncode}): {(stdout + stderr)[:200]}") from exc
    text = out.get("result") or ""
    if p.returncode != 0 or out.get("is_error"):
        if any(m in text.lower() for m in LIMIT_MARKERS):
            raise LimitHit(text[:200])
        if any(m in text.lower() for m in NO_ANSWER_MARKERS):
            raise NoAnswer(text[:200])
        raise InfraError(f"CLI error (rc {p.returncode}): {text[:200]}")
    usage = out.get("usage") or {}
    meta.update(cost_usd=out.get("total_cost_usd"), turns=out.get("num_turns"),
                input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                model=model, image_digest=rt.image)
    return text, meta


def _post(url: str, headers: dict, body: dict, timeout: float = 600) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _anthropic(model: str, prompt: str, track: str, workdir: str | None = None, timeout: int = 900,
               max_calls: int = MAX_TOOL_TURNS, sandbox_s: int = SANDBOX_S,
               kit: str = kits.DEFAULT) -> tuple[str, dict]:
    deadline = Deadline(timeout, f"anthropic:{model}")
    key = os.environ["ANTHROPIC_API_KEY"]
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    tools = [{"name": "run_python", "description": tool_desc(kit),
              "input_schema": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}]
    msgs = [{"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    for _ in range(max_calls + 1):
        body = {"model": model, "max_tokens": 16000, "system": SYSTEM, "messages": msgs}
        if track == "analyst":
            body["tools"] = tools
        r = deadline.post("https://api.anthropic.com/v1/messages", headers, body)
        for k in usage:
            usage[k] += (r.get("usage") or {}).get(k, 0)
        msgs.append({"role": "assistant", "content": r["content"]})
        calls = [c for c in r["content"] if c.get("type") == "tool_use"]
        if not calls:
            return "".join(c.get("text", "") for c in r["content"]), {"model": model, **usage}
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": c["id"],
             "content": _tool(c["input"].get("code", ""), workdir, sandbox_s, deadline, kit)}
            for c in calls]})
    return "", {"model": model, "error": "tool turn limit", **usage}


def _openai(model: str, prompt: str, track: str, workdir: str | None = None, timeout: int = 900,
            max_calls: int = MAX_TOOL_TURNS, sandbox_s: int = SANDBOX_S,
            kit: str = kits.DEFAULT) -> tuple[str, dict]:
    deadline = Deadline(timeout, f"openai:{model}")
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}", "Content-Type": "application/json"}
    tools = [{"type": "function", "function": {"name": "run_python", "description": tool_desc(kit), "parameters": {
        "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}}]
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    for _ in range(max_calls + 1):
        body = {"model": model, "messages": msgs}
        if track == "analyst":
            body["tools"] = tools
        r = deadline.post(f"{base}/chat/completions", headers, body)
        u = r.get("usage") or {}
        usage["input_tokens"] += u.get("prompt_tokens", 0)
        usage["output_tokens"] += u.get("completion_tokens", 0)
        m = r["choices"][0]["message"]
        msgs.append(m)
        calls = m.get("tool_calls") or []
        if not calls:
            return m.get("content") or "", {"model": model, **usage}
        for c in calls:
            code = json.loads(c["function"].get("arguments") or "{}").get("code", "")
            msgs.append({"role": "tool", "tool_call_id": c["id"], "content": _tool(code, workdir, sandbox_s, deadline, kit)})
    return "", {"model": model, "error": "tool turn limit", **usage}


MUSE_WORKSPACE = Path(os.environ.get("VB_MUSE_WORKSPACE", "/tmp/valuation-bench-muse"))


def _muse(model: str, prompt: str, track: str, timeout: int, effort: str | None = None) -> tuple[str, dict]:
    if track != "closed-book":
        raise InfraError("muse: the analyst track needs a working Muse sandbox; run closed-book only")
    MUSE_WORKSPACE.mkdir(parents=True, exist_ok=True)
    pf = MUSE_WORKSPACE / f"prompt-{os.getpid()}-{time.time_ns()}.txt"
    pf.write_text(f"{SYSTEM}\n\n{prompt}")
    t0 = time.time()
    try:
        p = subprocess.run(["muse", "exec", "--json", "--preset", "empty", "--model", model,
                            "--max-model-steps", "4", "--prompt-file", str(pf),
                            *(["--reasoning-effort", effort] if effort else [])],
                           capture_output=True, text=True, timeout=timeout, cwd=MUSE_WORKSPACE, check=False)
    finally:
        pf.unlink(missing_ok=True)
    events = []
    for line in p.stdout.splitlines():
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    by_type = {e.get("payload_type"): e.get("payload") or {} for e in events}
    usage = by_type.get("run.usage", {})
    allowance = usage.get("allowance") or {}
    window = (allowance.get("window") or {}).get("used_percent")
    weekly = (allowance.get("weekly") or {}).get("used_percent")
    tokens = (usage.get("models") or [{}])[0]
    meta = {"seconds": round(time.time() - t0, 1), "returncode": p.returncode, "model": model,
            "input_tokens": tokens.get("input_tokens"), "output_tokens": tokens.get("output_tokens"),
            "reasoning_tokens": tokens.get("reasoning_tokens"), "window_used_pct": window,
            "weekly_used_pct": weekly}
    term = by_type.get("run.terminal.completed")
    text = (term or {}).get("text") or ""
    if p.returncode != 0 or term is None or term.get("terminal") != "completed":
        detail = (text or p.stderr or p.stdout)[-300:]
        if any(m in detail.lower() for m in LIMIT_MARKERS) or (window or 0) >= 100 or (weekly or 0) >= 100:
            raise LimitHit(f"muse: {detail[:200]}")
        raise InfraError(f"muse error (rc {p.returncode}): {detail[:200]}")
    if (window or 0) >= 95 or (weekly or 0) >= 95:
        meta["near_limit"] = True
    return text, meta
