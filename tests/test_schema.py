import json
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "schema" / "task.schema.json").read_text())


def test_schema_is_valid():
    Draft202012Validator.check_schema(SCHEMA)


def test_every_shipped_task_matches_the_schema():
    validator = Draft202012Validator(SCHEMA)
    paths = sorted((ROOT / "tasks").glob("*/*.json"))
    assert {p.parent.name for p in paths} >= {"dev", "dev-v0.2", "practice-fed-pnl", "practice-options"}
    for path in paths:
        errors = sorted(validator.iter_errors(json.loads(path.read_text())), key=str)
        assert not errors, f"{path.name}: {errors[0].message}"
