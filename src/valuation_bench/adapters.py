"""Model adapters: each returns (reply_text, meta) for one rendered prompt.

- claude-cli:<model>   the local Claude Code CLI (`claude -p`), e.g. claude-cli:sonnet.
                       Closed-book: no tools. Tool-use: only the `vbpy` sandbox command.
- anthropic:<model>    Anthropic Messages API (ANTHROPIC_API_KEY), own tool loop.
- openai:<model>       any OpenAI-compatible chat API (OPENAI_BASE_URL, OPENAI_API_KEY), own tool loop.

Every adapter sees the same prompt (prompt.render) and, for tool-use, the same
single tool: run Python in the sandbox.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from . import sandbox

SYSTEM = ("You are being evaluated on financial valuation. Answer precisely. "
          "Always finish with the required fenced json answers block.")
TOOL_DESC = "Run Python 3 code (numpy available, no internet, no finance libraries). Returns stdout/stderr."
VBPY = Path(__file__).resolve().parents[2] / "scripts" / "vbpy"
MAX_TOOL_TURNS = 12
LIMIT_MARKERS = ("hit your session limit", "usage limit", "rate limit", "limit reached")


class InfraError(RuntimeError):
    """The call failed for a reason that is not the model's answer: never score it."""


class LimitHit(InfraError):
    """The account's usage limit: stop the run and resume later."""


def run(adapter: str, prompt: str, track: str, timeout: int = 900) -> tuple[str, dict]:
    kind, _, model = adapter.partition(":")
    if kind == "claude-cli":
        return _claude_cli(model, prompt, track, timeout)
    if kind == "anthropic":
        return _anthropic(model, prompt, track)
    if kind == "openai":
        return _openai(model, prompt, track)
    raise ValueError(f"unknown adapter {adapter!r}")


def _claude_cli(model: str, prompt: str, track: str, timeout: int) -> tuple[str, dict]:
    cmd = ["claude", "-p", "--model", model, "--output-format", "json", "--no-session-persistence",
           "--system-prompt", SYSTEM]
    if track == "closed-book":
        cmd += ["--tools", ""]
    else:
        prompt += (f"\n\nTo run Python, use the Bash tool with exactly: `{VBPY} <<'PY'` then your code "
                   "then `PY` on its own line. No other commands are allowed.")
        cmd += ["--tools", "Bash", "--allowedTools", f"Bash({VBPY}:*)", "--max-turns", str(MAX_TOOL_TURNS * 2)]
    t0 = time.time()
    p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, check=False,
                       cwd="/tmp", env={**os.environ, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    meta = {"seconds": round(time.time() - t0, 1), "returncode": p.returncode}
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError as exc:
        raise InfraError(f"unparseable CLI output (rc {p.returncode}): {(p.stdout + p.stderr)[:200]}") from exc
    text = out.get("result") or ""
    if p.returncode != 0 or out.get("is_error"):
        if any(m in text.lower() for m in LIMIT_MARKERS):
            raise LimitHit(text[:200])
        raise InfraError(f"CLI error (rc {p.returncode}): {text[:200]}")
    usage = out.get("usage") or {}
    meta.update(cost_usd=out.get("total_cost_usd"), turns=out.get("num_turns"),
                input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                model=model)
    return out.get("result") or "", meta


def _post(url: str, headers: dict, body: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read())


def _anthropic(model: str, prompt: str, track: str) -> tuple[str, dict]:
    key = os.environ["ANTHROPIC_API_KEY"]
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    tools = [{"name": "run_python", "description": TOOL_DESC,
              "input_schema": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}]
    msgs = [{"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    for _ in range(MAX_TOOL_TURNS + 1):
        body = {"model": model, "max_tokens": 16000, "system": SYSTEM, "messages": msgs}
        if track == "tool-use":
            body["tools"] = tools
        r = _post("https://api.anthropic.com/v1/messages", headers, body)
        for k in usage:
            usage[k] += (r.get("usage") or {}).get(k, 0)
        msgs.append({"role": "assistant", "content": r["content"]})
        calls = [c for c in r["content"] if c.get("type") == "tool_use"]
        if not calls:
            return "".join(c.get("text", "") for c in r["content"]), {"model": model, **usage}
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": c["id"], "content": sandbox.run(c["input"].get("code", ""))}
            for c in calls]})
    return "", {"model": model, "error": "tool turn limit", **usage}


def _openai(model: str, prompt: str, track: str) -> tuple[str, dict]:
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}", "Content-Type": "application/json"}
    tools = [{"type": "function", "function": {"name": "run_python", "description": TOOL_DESC, "parameters": {
        "type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}}]
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    for _ in range(MAX_TOOL_TURNS + 1):
        body = {"model": model, "messages": msgs}
        if track == "tool-use":
            body["tools"] = tools
        r = _post(f"{base}/chat/completions", headers, body)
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
            msgs.append({"role": "tool", "tool_call_id": c["id"], "content": sandbox.run(code)})
    return "", {"model": model, "error": "tool turn limit", **usage}
