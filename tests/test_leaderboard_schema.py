"""schema/leaderboard.schema.json: every published row validates as written (metric 5)."""
import json
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "schema" / "leaderboard.schema.json").read_text())
BOARD = json.loads((ROOT / "results" / "leaderboard.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA)


def _errors(board: dict) -> list:
    return list(VALIDATOR.iter_errors(board))


def test_schema_is_valid():
    Draft202012Validator.check_schema(SCHEMA)


def test_every_published_row_validates_unchanged():
    assert BOARD["rows"]
    before = json.dumps(BOARD, sort_keys=True)
    assert not _errors(BOARD)
    assert json.dumps(BOARD, sort_keys=True) == before
    assert not any("tiers" in r or "by_tier" in r or "by_level" in r for r in BOARD["rows"])


# VB-31: the 13 rows rescored pass/fail, in score order with ties keeping file order.
WANT_SCORES = {
    ("claude-cli:opus", "analyst", "ledger-models"): (100.0, {"bonds": 100.0}),
    ("claude-cli:opus", "analyst", "plain"): (100.0, {"bonds": 100.0}),
    ("claude-cli:sonnet", "analyst", "ledger-models"): (100.0, {"bonds": 100.0}),
    ("claude-cli:opus", "tool-use", None): (
        97.27, {"bonds": 93.27, "equities": 99.04, "options": 100.0, "rates-fx": 97.44}),
    ("muse:muse-wonder-1.0", "closed-book", None): (
        95.29, {"bonds": 93.27, "equities": 98.08, "options": 93.59, "rates-fx": 95.73}),
    ("muse:muse-spark-1.3", "closed-book", None): (
        95.29, {"bonds": 89.42, "equities": 97.12, "options": 100.0, "rates-fx": 95.73}),
    ("claude-cli:opus", "closed-book", None): (
        95.04, {"bonds": 86.54, "equities": 97.12, "options": 100.0, "rates-fx": 97.44}),
    ("claude-cli:sonnet", "tool-use", None): (
        95.04, {"bonds": 89.42, "equities": 98.08, "options": 100.0, "rates-fx": 94.02}),
    ("muse:muse-ember-1.1", "closed-book", None): (
        90.57, {"bonds": 85.58, "equities": 91.35, "options": 97.44, "rates-fx": 89.74}),
    ("claude-cli:sonnet", "analyst", "plain"): (83.33, {"bonds": 83.33}),
    ("claude-cli:sonnet", "closed-book", None): (
        78.91, {"bonds": 64.42, "equities": 87.5, "options": 83.33, "rates-fx": 81.2}),
    ("claude-cli:haiku", "tool-use", None): (
        65.76, {"bonds": 47.12, "equities": 78.85, "options": 79.49, "rates-fx": 61.54}),
    ("claude-cli:haiku", "closed-book", None): (
        26.3, {"bonds": 15.38, "equities": 40.38, "options": 3.85, "rates-fx": 38.46}),
}


def _key(r: dict) -> tuple:
    return (r["model"], r["track"], r.get("kit"))


def test_published_rows_match_the_pass_fail_table():
    assert len(BOARD["rows"]) == 13
    assert [_key(r) for r in BOARD["rows"]] == list(WANT_SCORES)
    for r in BOARD["rows"]:
        score, by_area = WANT_SCORES[_key(r)]
        assert r["score"] == score and r["by_area"] == by_area, _key(r)
        assert "by_level" not in r, _key(r)
