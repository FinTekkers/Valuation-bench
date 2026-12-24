"""Per-task limits reach every adapter: tool calls, seconds per sandbox call and seconds per run.

No model is called: subprocess.run, _post and sandbox.run are fakes, and claude-cli's container
runtime and login are stand-ins.
"""
import subprocess
from types import SimpleNamespace

import pytest

from valuation_bench import adapters, containers, sandbox

BASH = ("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS")


RT = containers.Runtime("/usr/bin/podman", "sha256:" + "0" * 64)


@pytest.fixture
def cli_calls(monkeypatch):
    monkeypatch.setattr(containers, "require", lambda kit, track: RT)
    monkeypatch.setattr(containers, "read_token", lambda min_valid_s: "test-token")
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return SimpleNamespace(returncode=0, stdout='{"result": "ok", "usage": {}}', stderr="")

    monkeypatch.setattr(containers.subprocess, "run", fake_run)
    return calls


def ctr_env(cmd: list[str]) -> dict[str, str]:
    """The NAME=value pairs a client container command sets with -e."""
    return dict(cmd[i + 1].split("=", 1) for i, a in enumerate(cmd) if a == "-e" and "=" in cmd[i + 1])


def test_claude_cli_honours_task_limits(cli_calls):
    adapters.run("claude-cli:sonnet", "p", "analyst", timeout=3600, max_calls=40, sandbox_s=300)
    cmd, kw = cli_calls[0]
    assert cmd[cmd.index("--max-turns") + 1] == "80"
    assert kw["timeout"] == 3600
    assert ctr_env(cmd)["VB_SANDBOX_S"] == "300"
    for k in BASH:  # the CLI's Bash tool would otherwise stop vbpy after 120 s
        assert int(ctr_env(cmd)[k]) >= 300 * 1000


def test_claude_cli_defaults(cli_calls):
    adapters.run("claude-cli:sonnet", "p", "analyst")
    cmd, kw = cli_calls[0]
    assert cmd[cmd.index("--max-turns") + 1] == "24"
    assert kw["timeout"] == 900
    assert ctr_env(cmd)["VB_SANDBOX_S"] == "60"
    assert ctr_env(cmd)["DISABLE_AUTOUPDATER"] == "1"
    assert not any(k in ctr_env(cmd) for k in BASH)  # no override: the CLI's own 120 s covers 60 s
    assert "test-token" not in " ".join(cmd) and kw["env"][containers.TOKEN_ENV] == "test-token"


def _tool_loop(monkeypatch, kind):
    """A model that always asks for one more tool call; returns (posts, sandbox timeouts)."""
    posts, runs = [], []
    if kind == "anthropic":
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
        reply = {"content": [{"type": "tool_use", "id": "t", "name": "run_python", "input": {"code": "1"}}]}
    else:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        call = {"id": "c", "type": "function", "function": {"name": "run_python", "arguments": '{"code": "1"}'}}
        reply = {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]}

    def post(url, headers, body, timeout=600):
        posts.append(timeout)
        return reply

    monkeypatch.setattr(adapters, "_post", post)
    monkeypatch.setattr(sandbox, "run", lambda code, timeout=60, cwd=None, **k: runs.append(timeout) or "out")
    return posts, runs


@pytest.mark.parametrize("kind", ["anthropic", "openai"])
def test_api_adapters_honour_max_calls_and_sandbox_s(monkeypatch, kind):
    posts, runs = _tool_loop(monkeypatch, kind)
    reply, meta = adapters.run(f"{kind}:m", "p", "analyst", max_calls=3, sandbox_s=7)
    assert len(posts) == 4 and runs == [7, 7, 7, 7]
    assert reply == "" and meta["error"] == "tool turn limit"


@pytest.mark.parametrize("kind", ["anthropic", "openai"])
def test_api_adapters_defaults(monkeypatch, kind):
    posts, runs = _tool_loop(monkeypatch, kind)
    adapters.run(f"{kind}:m", "p", "analyst")
    assert len(posts) == 13 and runs == [60] * 13


class Clock:
    def __init__(self, step):
        self.t, self.step = 0.0, step

    def __call__(self):
        self.t += self.step
        return self.t


@pytest.mark.parametrize("kind", ["anthropic", "openai"])
def test_api_adapters_enforce_timeout_s(monkeypatch, kind):
    posts, runs = _tool_loop(monkeypatch, kind)
    monkeypatch.setattr(adapters.time, "monotonic", Clock(100.0))
    with pytest.raises(subprocess.TimeoutExpired):
        adapters.run(f"{kind}:m", "p", "analyst", timeout=1000, max_calls=40)
    assert 0 < len(posts) < 41
    assert all(t <= 1000 for t in posts)  # each request gets at most the time left
    assert all(t <= 60 for t in runs)


@pytest.mark.parametrize("kind", ["anthropic", "openai"])
def test_a_request_cut_off_by_the_deadline_times_the_run_out(monkeypatch, kind):
    _tool_loop(monkeypatch, kind)
    clock = Clock(1.0)
    monkeypatch.setattr(adapters.time, "monotonic", clock)

    def slow(url, headers, body, timeout=600):
        clock.t += timeout
        raise TimeoutError("timed out")

    monkeypatch.setattr(adapters, "_post", slow)
    with pytest.raises(subprocess.TimeoutExpired):
        adapters.run(f"{kind}:m", "p", "analyst", timeout=50)


def test_an_api_error_before_the_deadline_is_not_a_timeout(monkeypatch):
    _tool_loop(monkeypatch, "openai")

    def refused(url, headers, body, timeout=600):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(adapters, "_post", refused)
    with pytest.raises(ConnectionRefusedError):
        adapters.run("openai:m", "p", "analyst", timeout=50)


@pytest.fixture
def launched(monkeypatch):
    """sandbox.run's subprocess limit, without starting a sandbox."""
    seen = []
    monkeypatch.setattr(sandbox, "ensure", lambda *a, **k: None)

    def fake_run(cmd, **kw):
        seen.append((cmd, kw["timeout"]))
        return SimpleNamespace(returncode=0, stdout="1\n", stderr=sandbox.READY)

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    return seen


def test_sandbox_reads_vb_sandbox_s_at_call_time(monkeypatch, launched):
    monkeypatch.delenv("VB_SANDBOX_S", raising=False)
    sandbox.run("print(1)")
    monkeypatch.setenv("VB_SANDBOX_S", "123")  # set after import
    sandbox.run("print(1)")
    sandbox.run("print(1)", timeout=60)  # an explicit limit wins
    assert [t for _, t in launched] == [60 + sandbox.GRACE, 123 + sandbox.GRACE, 60 + sandbox.GRACE]
    cmd = launched[1][0]
    assert cmd[cmd.index("--timeout") + 1] == "122"


@pytest.mark.parametrize("kit", ["plain", "ledger-models"])
def test_claude_cli_passes_the_kit_to_vbpy(cli_calls, monkeypatch, kit):
    from valuation_bench import kits

    brokers = []

    class Spy(containers.Broker):
        def __init__(self, rt, k, *a, **kw):
            brokers.append(k)
            super().__init__(rt, k, *a, **kw)

    monkeypatch.setattr(containers, "Broker", Spy)
    adapters.run("claude-cli:sonnet", "p", "analyst", kit=kit)
    _, kw = cli_calls[0]
    assert brokers == [kits.get(kit)]  # the host's broker runs the kit; the client cannot pick it
    assert "weighted_average_purchase_price" not in kw["input"]


@pytest.mark.parametrize("kind", ["anthropic", "openai"])
@pytest.mark.parametrize("kit", ["plain", "ledger-models"])
def test_api_adapters_describe_and_run_the_kit(monkeypatch, kind, kit):
    from valuation_bench import kits

    bodies, kits_run = [], []
    if kind == "anthropic":
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
        reply = {"content": [{"type": "text", "text": "done"}]}
    else:
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        reply = {"choices": [{"message": {"role": "assistant", "content": "done"}}]}
    monkeypatch.setattr(adapters, "_post", lambda url, headers, body, timeout=600: bodies.append(body) or reply)
    monkeypatch.setattr(sandbox, "run", lambda code, **k: kits_run.append(k["kit"]) or "out")
    adapters.run(f"{kind}:m", "p", "analyst", kit=kit)
    tool = bodies[0]["tools"][0]
    desc = tool["description"] if kind == "anthropic" else tool["function"]["description"]
    assert desc == kits.get(kit).tool_desc
    assert adapters._tool("1", None, kit=kit) == "out" and kits_run == [kits.get(kit)]
