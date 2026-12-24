"""Guardrails, with a fake engine: the credentials file is never mounted and the token travels by
name only; the token never lands in a reply, summary or printed line; the prompt the model sees is
today's; the other adapters' summaries are unchanged."""
from __future__ import annotations

import json

import pytest
from container_helpers import FAKE_IMAGE, ROOT

from valuation_bench import adapters, cli, containers

TASKS = ROOT / "tasks" / "dev-v0.2"
# The claude-cli tool note before VB-13, with only the vbpy path replaced.
TODAYS_NOTE = ("\n\nTo run Python, use the Bash tool with exactly: `/opt/vb/vbpy <<'PY'` then your "
               "code then `PY` on its own line. No other commands are allowed.")


def test_no_credentials_mount_and_token_by_name_only(fake_engine, fake_login, monkeypatch):
    monkeypatch.setenv("FAKE_CLIENT_CODE", "print(1)")
    adapters.run("claude-cli:haiku", "p", "analyst")
    (client,) = fake_engine.clients()
    argv = client["argv"]
    assert client["has_token"], "control: the engine got the token in its env"
    assert not any(fake_login in a for a in argv)
    i = argv.index("-e", argv.index(containers.TOKEN_ENV) - 1)
    assert argv[i + 1] == containers.TOKEN_ENV  # by name: the value comes from the engine's env
    sources = [argv[j + 1].split(":")[0] for j, a in enumerate(argv) if a in ("-v", "--mount")]
    assert sources and not [s for s in sources if ".claude" in s or ".credentials" in s]
    assert set(client["mounts"]) == {"/task", "/tmp", "/run/vb"}
    (code,) = fake_engine.runs("vb-code-")[-1:]
    assert not code["has_token"] and "-e" not in code["argv"]
    assert client["tool"]["ok"] is True


def test_the_prompt_note_is_todays(fake_engine, fake_login):
    adapters.run("claude-cli:haiku", "the prompt", "analyst")
    (client,) = fake_engine.clients()
    assert client["stdin"] == "the prompt" + TODAYS_NOTE
    argv = client["argv"]
    assert argv[argv.index("--allowedTools") + 1] == "Bash(/opt/vb/vbpy:*)"
    assert argv[argv.index("--max-turns") + 1] == "24"


def _scan(out, token):
    return [p.name for p in out.iterdir() if token in p.read_text()]


@pytest.mark.parametrize("track", ["closed-book", "analyst"])
def test_token_absent_from_replies_and_summary(tmp_path, fake_engine, fake_login, monkeypatch,
                                               capsys, track):
    monkeypatch.setenv("FAKE_CLI_OUT", json.dumps({"result": "my answer {TOKEN}", "usage": {}}))
    out = tmp_path / "run"
    cli.main(["run", "--tasks", str(TASKS), "--adapter", "claude-cli:haiku", "--track", track,
              "--limit", "1", "--out", str(out)])
    said = capsys.readouterr()
    assert fake_login not in said.out + said.err
    assert _scan(out, fake_login) == []
    (rec,) = [json.loads(line) for line in (out / "replies.jsonl").read_text().splitlines()]
    assert rec["reply"] == f"my answer {containers.REDACTED}"  # control: the CLI did print it
    summary = json.loads((out / "summary.json").read_text())
    assert summary["image_digest"] == FAKE_IMAGE and rec["image_digest"] == FAKE_IMAGE


@pytest.mark.parametrize("cli_out", ["crash {TOKEN}", json.dumps({"result": "bad {TOKEN}",
                                                                   "is_error": True})],
                         ids=["unparseable", "cli-error"])
def test_token_absent_from_failures(tmp_path, fake_engine, fake_login, monkeypatch, capsys, cli_out):
    monkeypatch.setenv("FAKE_CLI_OUT", cli_out)
    monkeypatch.setenv("FAKE_CLI_RC", "1")
    with pytest.raises(adapters.InfraError) as exc:
        adapters.run("claude-cli:haiku", "p", "closed-book")
    assert fake_login not in str(exc.value) and containers.REDACTED in str(exc.value)
    out = tmp_path / "run"
    with pytest.raises(SystemExit):
        cli.main(["run", "--tasks", str(TASKS), "--adapter", "claude-cli:haiku", "--track",
                  "closed-book", "--limit", "1", "--out", str(out)])
    said = capsys.readouterr()
    assert fake_login not in said.out + said.err and containers.REDACTED in said.out
    assert _scan(out, fake_login) == []


def test_resume_refuses_another_image(tmp_path, fake_engine, fake_login, monkeypatch):
    out = tmp_path / "run"
    out.mkdir()
    tid = min(p.stem for p in TASKS.glob("*.json"))
    (out / "replies.jsonl").write_text(json.dumps({
        "id": tid, "track": "closed-book", "adapter": "claude-cli:haiku", "kit": "plain",
        "ledger_models_version": None, "image_digest": "sha256:" + "ef" * 32, "reply": "", "meta": {}}) + "\n")
    with pytest.raises(SystemExit, match="runner image"):
        cli.main(["run", "--tasks", str(TASKS), "--adapter", "claude-cli:haiku", "--track",
                  "closed-book", "--limit", "2", "--out", str(out)])
    assert not fake_engine.clients()


def test_other_adapters_record_no_image(tmp_path, monkeypatch):
    assert adapters.prepare("anthropic:m", "plain", "closed-book") == {"ledger_models_version": None}
    assert adapters.prepare("openai:m", "plain", "closed-book") == {"ledger_models_version": None}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(adapters, "_post", lambda *a, **k: {"content": [{"type": "text", "text": "x"}]})
    out = tmp_path / "run"
    cli.main(["run", "--tasks", str(TASKS), "--adapter", "anthropic:m", "--track", "closed-book",
              "--limit", "1", "--out", str(out)])
    summary = json.loads((out / "summary.json").read_text())
    rec = json.loads((out / "replies.jsonl").read_text())
    assert "image_digest" not in summary and "image_digest" not in rec
    assert list(summary)[:7] == ["model", "track", "set", "reasoning", "run_date", "kit",
                                 "ledger_models_version"]
