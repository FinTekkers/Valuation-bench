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
    assert not any("tiers" in r or "by_tier" in r for r in BOARD["rows"])
