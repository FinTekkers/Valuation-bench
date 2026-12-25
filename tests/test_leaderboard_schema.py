"""schema/leaderboard.schema.json: every published row validates as written (metric 5), and the
optional `tiers` is strict: keys "1", "2" and "3", each a percentage or null."""
import copy
import json
from pathlib import Path

import pytest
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
    assert not any("tiers" in r for r in BOARD["rows"])


def _with_row(**change) -> dict:
    board = copy.deepcopy(BOARD)
    board["rows"][0].update(change)
    return board


def test_a_row_with_tiers_validates():
    assert not _errors(_with_row(tiers={"1": 80.0, "2": None, "3": None}))


@pytest.mark.parametrize("change", [
    {"tiers": {"1": 80.0, "2": None, "3": None, "4": 50.0}},
    {"tiers": {"1": 80.0, "2": None}},
    {"tiers": {"1": "80", "2": None, "3": None}},
    {"by_tier": {"1": 80.0}},
], ids=["key-4", "missing-key", "string", "by_tier"])
def test_a_bad_tiers_row_fails(change):
    assert _errors(_with_row(**change))
