"""Run summaries and leaderboard rows by tier (metric 3), and the guardrail that adding tiers
changes nothing for untiered runs.

tests/fixtures/pre_tier/ was captured before tiers existed: replies to old option tasks and Fed
P&L practice tasks, graded with `valuation-bench grade`, and that summary run through
`valuation-bench leaderboard`. tests/fixtures/mixed_tier_run/ is a run of tier 1 option
practice tasks and Fed P&L practice tasks with its expected summary.
"""
import hashlib
import json
from pathlib import Path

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
    assert want["by_tier"] == {"1": 97.37}  # option tasks only; Fed P&L tasks have no tier
    assert {t["area"] for t in tasks.values() if "tier" not in t} == {"bonds"}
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


def test_tiered_summary_gives_tiers_not_by_tier(tmp_path):
    out, summary = tmp_path / "leaderboard.json", tmp_path / "summary.json"
    summary.write_bytes((MIXED / "expected_summary.json").read_bytes())
    cli.main(["leaderboard", str(summary), "--test-set", "0.2", "--out", str(out)])
    row = json.loads(out.read_text())["rows"][0]
    assert row["tiers"] == {"1": 97.37, "2": None, "3": None}
    assert "by_tier" not in row and row["by_level"] == {"3": 97.37, "4": 85.71}


def test_dev_set_files_are_unchanged():
    want = json.loads((PRE / "tasks_dev.sha256.json").read_text())
    dev = ROOT / "tasks" / "dev"
    got = {str(p.relative_to(dev)): hashlib.sha256(p.read_bytes()).hexdigest()
           for p in sorted(dev.rglob("*")) if p.is_file()}
    assert got == want
