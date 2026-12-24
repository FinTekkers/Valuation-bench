"""Metric 5, scripted (opt-in: `pytest -m e2e_live tests/container`): one practice task per kit
through the real client and code containers with claude-cli:haiku and the host's Claude login.
It calls the model, so it never runs by default."""
from __future__ import annotations

import json

import pytest
from container_helpers import ROOT, files_holding

from valuation_bench import cli, containers

pytestmark = [pytest.mark.e2e_live, pytest.mark.container]


@pytest.mark.parametrize("kit", ["plain", "ledger-models"])
def test_one_practice_task(tmp_path, kit):
    out = tmp_path / f"run-{kit}"
    cli.main(["run", "--tasks", str(ROOT / "tasks" / "dev-v0.2"), "--adapter", "claude-cli:haiku",
              "--track", "analyst", "--kit", kit, "--limit", "1", "--out", str(out)])
    summary = json.loads((out / "summary.json").read_text())
    (rec,) = [json.loads(line) for line in (out / "replies.jsonl").read_text().splitlines()]
    assert "error" not in rec["meta"] and rec["reply"]
    assert summary["image_digest"] == containers.pinned_image()
    assert (summary["ledger_models_version"] is None) == (kit == "plain")
    token = containers.read_token(min_valid_s=0)
    assert files_holding(out, token) == []
