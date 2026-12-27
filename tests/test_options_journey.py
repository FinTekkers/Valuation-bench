"""Offline journey over the option practice set, in each kit: export prompts, grade replies,
read the summary, build the leaderboard row (metrics 3 and 5). No model call."""
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import cli, kits

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "tasks" / "practice-options"
ANSWERS = ROOT / "answers" / "practice-options"
SCHEMA = json.loads((ROOT / "schema" / "leaderboard.schema.json").read_text())
AKAM_CALL_DELTA = "akam_call_75_20270115.delta"


def _reply(answers: dict) -> str:
    return "```json\n" + json.dumps({"answers": answers}) + "\n```"


@pytest.mark.parametrize("kit", list(kits.KITS))
def test_practice_journey(kit, tmp_path, capsys):
    cli.main(["prompts", "--tasks", str(TASKS), "--kit", kit])
    prompts = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    tasks = cli.load_dir(TASKS)
    assert sorted(p["id"] for p in prompts) == sorted(tasks)
    assert {p["track"] for p in prompts} == {"analyst"}
    assert all(kits.get(kit).rule in p["prompt"] for p in prompts)

    records = {p.stem: json.loads(p.read_text()) for p in ANSWERS.glob("*.json")}
    dec = records["options-portfolio-practice-camelot-2025-12-31"]
    sep = records["options-portfolio-practice-camelot-2025-09-30"]
    wrong = {**dec["answers"], AKAM_CALL_DELTA: dec["variants"]["short_sign_lost"][AKAM_CALL_DELTA]}
    replies = tmp_path / "replies.jsonl"
    replies.write_text("".join(json.dumps(r) + "\n" for r in (
        {"id": sep["id"], "track": "analyst", "reply": _reply(sep["answers"]), "meta": {}},
        {"id": dec["id"], "track": "analyst", "reply": _reply(wrong), "meta": {}})))
    args = ["grade", "--tasks", str(TASKS), "--replies", str(replies), "--model", "fixture:model",
            "--kit", kit, "--out", str(tmp_path / "run")]  # no --answers: the sibling directory
    if kit != kits.DEFAULT:
        args += ["--ledger-models-version", kits.LEDGER_MODELS_MIN]
    cli.main(args)
    capsys.readouterr()
    summary = json.loads((tmp_path / "run" / "summary.json").read_text())
    n = len(dec["answers"])
    score = round(100 * (1 + (n - 1) / n) / 2, 2)
    assert summary["score"] == score and "by_tier" not in summary
    assert summary["misses_by_diagnosis"] == {"short_sign_lost": 1}

    names = tmp_path / "names.json"
    names.write_text(json.dumps({"fixture:model": {"name": "Fixture", "maker": "Test"}}))
    board = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(tmp_path / "run" / "summary.json"), "--include-dev",
              "--test-set", "0.2", "--names", str(names), "--out", str(board)])
    data = json.loads(board.read_text())
    row = data["rows"][0]
    assert row["score"] == score and "tiers" not in row and "by_tier" not in row
    errors = list(Draft202012Validator(SCHEMA).iter_errors(data))
    assert not errors, errors[0].message
