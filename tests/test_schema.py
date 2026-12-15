import json
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "schema" / "task.schema.json").read_text())


def test_schema_is_valid():
    Draft202012Validator.check_schema(SCHEMA)


def test_every_dev_task_matches_the_schema():
    validator = Draft202012Validator(SCHEMA)
    for path in sorted((ROOT / "tasks" / "dev").glob("*.json")):
        errors = sorted(validator.iter_errors(json.loads(path.read_text())), key=str)
        assert not errors, f"{path.name}: {errors[0].message}"
