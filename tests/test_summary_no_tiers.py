"""Run summaries and leaderboard rows carry no tiers (metric 3): a run recorded with tiers still
loads and grades to the same scores, and runs recorded before tiers are unchanged.

tests/fixtures/pre_tier/ was captured before tiers existed: replies to old option tasks and Fed
P&L practice tasks, graded with `valuation-bench grade`, and that summary run through
`valuation-bench leaderboard`. tests/fixtures/mixed_tier_run/ is a run recorded while tasks had
tiers: option book practice tasks whose task files still carry `tier`, and Fed P&L practice
tasks. expected_summary.json is what it summarises to today; saved_summary.json is the summary
saved at the time, with `by_tier`.
"""
import hashlib
import json
from pathlib import Path

import pytest

from valuation_bench import cli

ROOT = Path(__file__).resolve().parent.parent
PRE = ROOT / "tests" / "fixtures" / "pre_tier"
MIXED = ROOT / "tests" / "fixtures" / "mixed_tier_run"
DATED = ("run_date", "generated")  # the only keys that depend on the day a test runs


def _grade(fx: Path, out: Path) -> Path:
    cli.main(["grade", "--tasks", str(fx / "tasks"), "--answers", str(fx / "answers"),
              "--replies", str(fx / "replies.jsonl"), "--model", "fixture:model", "--set", "test",
              "--out", str(out)])
    return out


def _as_of(text: str, golden: str) -> str:
    """`text` with its date keys set to the golden's, in the writer's own format."""
    data, want = json.loads(text), json.loads(golden)
    for k in DATED:
        if k in want:
            data[k] = want[k]
    return json.dumps(data, indent=2) + "\n"


def test_mixed_run_summary(tmp_path):
    golden = (MIXED / "expected_summary.json").read_text()
    want = json.loads(golden)
    tasks = cli.load_dir(MIXED / "tasks")
    rows = [json.loads(line) for line in (MIXED / "results.jsonl").read_text().splitlines()]
    meta = {k: want[k] for k in ("model", "track", "set", "reasoning", "run_date", "kit",
                                 "ledger_models_version", "submitted")}
    assert json.dumps(cli.summarise(rows, tasks, meta), indent=2) + "\n" == golden
    assert "by_tier" not in want and "tiers" not in want
    assert {t["area"] for t in tasks.values() if "tier" in t} == {"options"}  # recorded with tier
    # the same scores the run was saved with
    saved = json.loads((MIXED / "saved_summary.json").read_text())
    assert {k: v for k, v in saved.items() if k != "by_tier"} == want
    # the stored run is what grading its replies gives today
    out = _grade(MIXED, tmp_path / "run")
    assert _as_of((out / "summary.json").read_text(), golden) == golden


def test_untiered_run_is_unchanged(tmp_path):
    golden = (PRE / "summary.json").read_text()
    out = _grade(PRE, tmp_path / "run")
    assert _as_of((out / "summary.json").read_text(), golden) == golden
    assert "by_tier" not in json.loads(golden)
    # every score and diagnosis as before; the rows only gain the diagnoses list
    old = [json.loads(line) for line in (PRE / "results.jsonl").read_text().splitlines()]
    new = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
    for r in new:
        for o in r["outputs"]:
            matched = o.pop("diagnoses")
            assert not matched or matched[0] == o["diagnosis"]
    assert new == old


def test_untiered_summary_gives_the_same_leaderboard_row(tmp_path):
    golden = (PRE / "leaderboard.json").read_text()
    out = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(PRE / "summary.json"), "--test-set", "0.2", "--out", str(out)])
    assert _as_of(out.read_text(), golden) == golden
    assert "tiers" not in json.loads(golden)["rows"][0]


@pytest.mark.parametrize("tiers", [False, True], ids=["by_tier", "by_tier-and-tiers"])
def test_saved_summary_with_by_tier_gives_a_row_without_tiers(tmp_path, tiers):
    out, summary = tmp_path / "leaderboard.json", tmp_path / "summary.json"
    saved = json.loads((MIXED / "saved_summary.json").read_text())
    assert saved["by_tier"] == {"1": 97.37}
    if tiers:  # a row from an earlier leaderboard, fed back in as a summary
        saved["tiers"] = {"1": 97.37, "2": None, "3": None}
    summary.write_text(json.dumps(saved, indent=2) + "\n")
    cli.main(["leaderboard", str(summary), "--test-set", "0.2", "--out", str(out)])
    row = json.loads(out.read_text())["rows"][0]
    assert "by_tier" not in row and "tiers" not in row
    assert row["score"] == 91.54 and row["by_level"] == {"3": 97.37, "4": 85.71}


def test_dev_set_files_are_unchanged():
    want = json.loads((PRE / "tasks_dev.sha256.json").read_text())
    dev = ROOT / "tasks" / "dev"
    got = {str(p.relative_to(dev)): hashlib.sha256(p.read_bytes()).hexdigest()
           for p in sorted(dev.rglob("*")) if p.is_file()}
    assert got == want
