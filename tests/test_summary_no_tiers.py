"""Pass/fail scoring without levels or tiers: a task scores 1 only when every answer is
right, and a run's score is the share of tasks passed.

tests/fixtures/pre_tier/ was captured before tiers existed: replies to old option tasks and Fed
P&L practice tasks. summary.json is the partial-credit summary saved at the time (kept for the
rescore tests); expected_summary.json is what grading those replies gives today. Its task files
still carry `level`, as old-task fixtures. tests/fixtures/mixed_tier_run/ is a run recorded
while tasks had tiers: option book practice tasks whose task files still carry `tier`, and Fed
P&L practice tasks. expected_summary.json is what it summarises to today; saved_summary.json is
the summary saved at the time, with `by_tier` and `by_level`.
"""
import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import cli
from valuation_bench.grade import grade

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
    assert "by_tier" not in want and "tiers" not in want and "by_level" not in want
    assert {t["area"] for t in tasks.values() if "tier" in t} == {"options"}  # recorded with tier
    # the run's old scores were partial credit; only the pass/fail scores changed
    saved = json.loads((MIXED / "saved_summary.json").read_text())
    changed = {"score", "by_area", "by_level", "by_tier"}
    assert {k: v for k, v in saved.items() if k not in changed} == {
        k: v for k, v in want.items() if k not in changed}
    # the stored run is what grading its replies gives today
    out = _grade(MIXED, tmp_path / "run")
    assert _as_of((out / "summary.json").read_text(), golden) == golden


def test_untiered_run_is_unchanged(tmp_path):
    golden = (PRE / "expected_summary.json").read_text()
    out = _grade(PRE, tmp_path / "run")
    assert _as_of((out / "summary.json").read_text(), golden) == golden
    assert "by_level" not in json.loads(golden)
    # every answer result and diagnosis as before; tasks now score pass/fail and rows gain an area
    old = [json.loads(line) for line in (PRE / "results.jsonl").read_text().splitlines()]
    new = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
    assert [r["id"] for r in new] == [r["id"] for r in old]
    for r_new, r_old in zip(new, old):
        assert r_new.pop("area") in ("bonds", "options")
        new_score = r_new.pop("score")
        r_old.pop("score")
        assert new_score == (1.0 if all(o["correct"] for o in r_old["outputs"]) else 0.0)
        for o in r_new["outputs"]:
            matched = o.pop("diagnoses")
            assert not matched or matched[0] == o["diagnosis"]
        assert r_new == r_old


def test_untiered_summary_gives_the_same_leaderboard_row(tmp_path):
    golden = (PRE / "leaderboard.json").read_text()
    out = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(PRE / "summary.json"), "--tasks", str(PRE / "tasks"),
              "--test-set", "0.2", "--out", str(out)])
    assert _as_of(out.read_text(), golden) == golden
    row = json.loads(golden)["rows"][0]
    assert "tiers" not in row and "by_level" not in row


@pytest.mark.parametrize("tiers", [False, True], ids=["by_tier", "by_tier-and-tiers"])
def test_saved_summary_with_by_tier_gives_a_row_without_tiers(tmp_path, tiers):
    out, rundir = tmp_path / "leaderboard.json", tmp_path / "run"
    rundir.mkdir()
    saved = json.loads((MIXED / "saved_summary.json").read_text())
    assert saved["by_tier"] == {"1": 97.37}
    if tiers:  # a row from an earlier leaderboard, fed back in as a summary
        saved["tiers"] = {"1": 97.37, "2": None, "3": None}
    (rundir / "summary.json").write_text(json.dumps(saved, indent=2) + "\n")
    (rundir / "results.jsonl").write_text((MIXED / "results.jsonl").read_text())
    cli.main(["leaderboard", str(rundir / "summary.json"), "--tasks", str(MIXED / "tasks"),
              "--test-set", "0.2", "--out", str(out)])
    row = json.loads(out.read_text())["rows"][0]
    assert "by_tier" not in row and "tiers" not in row and "by_level" not in row
    assert row["score"] == 50.0 and row["by_area"] == {"bonds": 50.0, "options": 50.0}


def test_dev_set_files_are_unchanged():
    want = json.loads((PRE / "tasks_dev.sha256.json").read_text())
    dev = ROOT / "tasks" / "dev"
    got = {str(p.relative_to(dev)): hashlib.sha256(p.read_bytes()).hexdigest()
           for p in sorted(dev.rglob("*")) if p.is_file()}
    if got != want:  # compact report (ten files a line) instead of pytest's long diff
        items = sorted(got.items())
        lines = ["tasks/dev changed; reformat these entries as indent-1 JSON in",
                 "tests/fixtures/pre_tier/tasks_dev.sha256.json:"]
        for i in range(0, len(items), 10):
            lines.append(" ".join(f"{k}={v}" for k, v in items[i:i + 10]))
        raise AssertionError("\n".join(lines))


def test_committed_tasks_carry_no_level():
    validator = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
    seen = 0
    for d in ("dev", "dev-v0.2", "practice-fed-pnl", "practice-options", "practice-options-moves"):
        for p in sorted((ROOT / "tasks" / d).glob("*.json")):
            task = json.loads(p.read_text())
            assert "level" not in task, p
            assert not list(validator.iter_errors(task)), p
            seen += 1
    assert seen > 200


def _record():
    return {"id": "vb31-t0", "answers": {"a": 10.0, "b": 20.0},
            "tolerances": {"a": {"kind": "absolute", "value": 0.01},
                           "b": {"kind": "absolute", "value": 0.01}},
            "units": {"a": "USD", "b": "USD"}, "variants": {}}


def test_task_with_one_wrong_answer_scores_zero():
    r = grade(_record(), '```json\n{"answers": {"a": 10.0, "b": 999.0}}\n```')
    assert r.score == 0.0 and [o.correct for o in r.outputs] == [True, False]


def test_task_all_right_scores_one():
    r = grade(_record(), '```json\n{"answers": {"a": 10.0, "b": 20.0}}\n```')
    assert r.score == 1.0 and all(o.correct for o in r.outputs)


def _task(tid: str, level: int | None = None) -> dict:
    t = {"id": tid, "area": "bonds", "template": "bonds.x", "instrument": {}, "market": {},
         "question": "q",
         "outputs": [{"name": "a", "unit": "USD", "tolerance": {"kind": "absolute", "value": 0.01},
                      "answer": 10.0},
                     {"name": "b", "unit": "USD", "tolerance": {"kind": "absolute", "value": 0.01},
                      "answer": 20.0}]}
    if level is not None:
        t["level"] = level
    return t


def _replies(*ids_and_right: tuple[str, bool]) -> str:
    out = []
    for tid, right in ids_and_right:
        out.append({"id": tid, "track": "closed-book",
                    "reply": '```json\n{"answers": {"a": 10.0, "b": %s}}\n```'
                    % (20.0 if right else 999.0)})
    return "".join(json.dumps(r) + "\n" for r in out)


def _task_dir(tmp_path: Path, tids: list[str], level: int | None = None) -> Path:
    tdir = tmp_path / "tasks"
    tdir.mkdir()
    for tid in tids:
        (tdir / f"{tid}.json").write_text(json.dumps(_task(tid, level)))
    return tdir


def test_run_score_is_share_passed(tmp_path):
    tdir = _task_dir(tmp_path, ["vb31-t0", "vb31-t1", "vb31-t2"])
    replies = tmp_path / "replies.jsonl"
    replies.write_text(_replies(("vb31-t0", True), ("vb31-t1", True), ("vb31-t2", False)))
    out = tmp_path / "run"
    cli.main(["grade", "--tasks", str(tdir), "--replies", str(replies), "--model", "fixture:model",
              "--set", "test", "--out", str(out)])
    summary = json.loads((out / "summary.json").read_text())
    assert summary["tasks"] == 3 and summary["score"] == 66.67
    assert summary["by_area"] == {"bonds": 66.67}


def test_new_run_has_no_level_or_by_level(tmp_path):
    tdir = _task_dir(tmp_path, ["vb31-t0"])
    replies = tmp_path / "replies.jsonl"
    replies.write_text(_replies(("vb31-t0", True)))
    out = tmp_path / "run"
    cli.main(["grade", "--tasks", str(tdir), "--replies", str(replies), "--model", "fixture:model",
              "--set", "test", "--out", str(out)])
    summary = json.loads((out / "summary.json").read_text())
    assert summary["score"] == 100.0 and "by_level" not in summary
    assert "level" not in json.dumps(summary)
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
    assert rows[0]["area"] == "bonds" and "level" not in json.dumps(rows)
    board = tmp_path / "board.json"
    cli.main(["leaderboard", str(out / "summary.json"), "--test-set", "0.2", "--out", str(board)])
    row = json.loads(board.read_text())["rows"][0]
    assert row["score"] == 100.0 and "by_level" not in row
    assert "level" not in json.dumps(row)


def test_old_task_with_level_loads_and_grades(tmp_path):
    tdir = _task_dir(tmp_path, ["vb31-old"], level=2)
    replies = tmp_path / "replies.jsonl"
    replies.write_text(_replies(("vb31-old", True)))
    out = tmp_path / "run"
    cli.main(["grade", "--tasks", str(tdir), "--replies", str(replies), "--model", "fixture:model",
              "--set", "test", "--out", str(out)])
    summary = json.loads((out / "summary.json").read_text())
    assert summary["score"] == 100.0 and "by_level" not in summary


def test_leaderboard_rescores_old_partial_credit_summary(tmp_path):
    old = json.loads((PRE / "summary.json").read_text())
    assert old["score"] == 53.71 and "by_level" in old  # the artifact is genuinely old-style
    out = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(PRE / "summary.json"), "--tasks", str(PRE / "tasks"),
              "--test-set", "0.2", "--out", str(out)])
    (row,) = json.loads(out.read_text())["rows"]
    assert row["score"] == 20.0 and row["by_area"] == {"bonds": 0.0, "options": 33.33}
    assert "by_level" not in row


def test_leaderboard_without_results_is_an_error_and_writes_nothing(tmp_path):
    rundir = tmp_path / "run"
    rundir.mkdir()
    (rundir / "summary.json").write_text((PRE / "summary.json").read_text())  # test set, no results
    out = tmp_path / "leaderboard.json"
    with pytest.raises(SystemExit, match="no results.jsonl"):
        cli.main(["leaderboard", str(rundir / "summary.json"), "--test-set", "0.2", "--out", str(out)])
    assert not out.exists()


def test_leaderboard_with_unknown_area_is_an_error_and_writes_nothing(tmp_path):
    rundir = tmp_path / "run"
    rundir.mkdir()
    (rundir / "summary.json").write_text((PRE / "summary.json").read_text())
    (rundir / "results.jsonl").write_text((PRE / "results.jsonl").read_text())  # rows carry no area
    out = tmp_path / "leaderboard.json"
    with pytest.raises(SystemExit, match="no area for task"):
        cli.main(["leaderboard", str(rundir / "summary.json"), "--test-set", "0.2", "--out", str(out)])
    assert not out.exists()


def test_leaderboard_skips_dev_summaries_before_the_results_check(tmp_path):
    rundir = tmp_path / "run"
    rundir.mkdir()
    dev = {**json.loads((PRE / "summary.json").read_text()), "set": "dev"}
    (rundir / "summary.json").write_text(json.dumps(dev))  # dev set, no results: filtered, no error
    out = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(rundir / "summary.json"), "--test-set", "0.2", "--out", str(out)])
    assert json.loads(out.read_text())["rows"] == []
