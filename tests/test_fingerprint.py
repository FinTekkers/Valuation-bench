import hashlib
import hmac
import json
import re
from pathlib import Path

import pytest

from valuation_bench import adapters, cli
from valuation_bench.fingerprint import task_set

ROOT = Path(__file__).resolve().parent.parent
KEY = bytes(range(32))
VERSION = "9.9"
# Distinctive markers, shaped like real ids ({template}-{seed}-{idx}), so a leak can't hide.
SEED = "424242"
IDS = [f"vbfix-tmpl-{SEED}-00{i}" for i in range(3)]
ANALYST_ID = f"vbfix-data-{SEED}-000"
ANSWER = 13579.2468
WINDOW = "vbfix-window-2031Q3"
REPLY = "```json\n" + json.dumps({"answers": {"v": ANSWER}}) + "\n```"


def _task(tid: str, **extra) -> dict:
    return {"id": tid, "area": "bonds", "template": "bonds.x", "instrument": {},
            "market": {"window": WINDOW, "seed": SEED}, "question": "q",
            "outputs": [{"name": "v", "unit": "USD",
                         "tolerance": {"kind": "absolute", "value": 0.01}, "answer": ANSWER}], **extra}


def _set(tmp_path: Path, key: bytes | None = KEY, version: str | None = VERSION) -> Path:
    d = tmp_path / "tasks" / "dev"
    d.mkdir(parents=True)
    for tid in IDS:
        (d / f"{tid}.json").write_text(json.dumps(_task(tid)))
    (d / f"{ANALYST_ID}.json").write_text(json.dumps(_task(ANALYST_ID, tracks=["analyst"])))
    if key is not None:
        (d / "set.key").write_bytes(key)
    if version is not None:
        (d / "set.version").write_text(version + "\n")
    return d


@pytest.fixture
def answering(monkeypatch):
    calls = []

    def answer(adapter, prompt, track, **kw):
        calls.append(adapter)
        return REPLY, {}

    monkeypatch.setattr(adapters, "run", answer)
    return calls


def _run(tdir: Path, out: Path, adapter="x:y", track="analyst", *extra) -> dict:
    cli.main(["run", "--tasks", str(tdir), "--adapter", adapter, "--track", track,
              "--out", str(out), *extra])
    return json.loads((out / "summary.json").read_text())


def _grade(tdir: Path, replies: list[dict], out: Path, model="my-model") -> dict:
    out.mkdir(parents=True, exist_ok=True)
    path = out.parent / f"{out.name}-replies.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in replies))
    cli.main(["grade", "--tasks", str(tdir), "--replies", str(path), "--model", model,
              "--out", str(out)])
    return json.loads((out / "summary.json").read_text())


def _replies(ids, track="analyst"):
    return [{"id": tid, "track": track, "reply": REPLY} for tid in ids]


def _expected(ids, key=KEY, version=VERSION) -> str:
    msg = "\n".join([version, *sorted(ids)]).encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def test_task_set_order_free_and_sensitive(tmp_path, answering):
    d = _set(tmp_path)
    base = task_set(d, IDS)
    assert base == task_set(d, list(reversed(IDS))) == task_set(d, [IDS[1], IDS[2], IDS[0]])
    assert task_set(d, [*IDS, ANALYST_ID]) != base  # add one
    assert task_set(d, IDS[:2]) != base  # remove one
    assert task_set(d, [*IDS[:2], ANALYST_ID]) != base  # swap one
    (d / "set.version").write_text("9.8\n")
    assert task_set(d, IDS) != base  # another test-set version
    (d / "set.version").write_text(VERSION + "\n")
    assert task_set(d, IDS) == base
    (d / "set.key").write_bytes(bytes(reversed(KEY)))
    assert task_set(d, IDS) != base  # another key
    (d / "set.key").unlink()
    assert task_set(d, IDS) is None
    assert "task_set" not in _run(d, tmp_path / "nokey")  # no set.key: no field at all


def test_grade_of_reordered_replies_gives_the_same_task_set(tmp_path):
    d = _set(tmp_path)
    ids = [*IDS, ANALYST_ID]
    a = _grade(d, _replies(ids), tmp_path / "a")
    b = _grade(d, _replies(list(reversed(ids))), tmp_path / "b")
    assert a["task_set"] == b["task_set"] == _expected(ids)


def test_the_practice_set_ships_its_key_and_v01_has_none():
    v2 = ROOT / "tasks" / "dev-v0.2"
    assert len((v2 / "set.key").read_bytes()) == 32
    assert (v2 / "set.version").read_text().strip() == "0.2"
    assert re.fullmatch(r"[0-9a-f]{64}", task_set(v2, cli.load_dir(v2)))
    v1 = ROOT / "tasks" / "dev"
    assert task_set(v1, cli.load_dir(v1)) is None


def test_plain_and_ledger_models_runs_pair_on_the_leaderboard(tmp_path, answering):
    d = _set(tmp_path)
    plain = _run(d, tmp_path / "plain", "plain:x", "analyst", "--effort", "low")
    kit = _run(d, tmp_path / "kit", "ledger-models:x", "analyst", "--effort", "high")
    assert plain["task_set"] == kit["task_set"] == _expected([*IDS, ANALYST_ID])
    board = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(tmp_path / "plain" / "summary.json"),
              str(tmp_path / "kit" / "summary.json"),
              "--test-set", VERSION, "--include-dev", "--out", str(board)])
    rows = {r["model"]: r for r in json.loads(board.read_text())["rows"]}
    assert rows["plain:x"]["task_set"] == plain["task_set"]
    assert rows["ledger-models:x"]["task_set"] == kit["task_set"]


def test_task_set_format_and_no_leak(tmp_path, answering):
    d = _set(tmp_path)
    s = _run(d, tmp_path / "run")
    assert re.fullmatch(r"[0-9a-f]{64}", s["task_set"])
    assert s["task_set"] == _expected([*IDS, ANALYST_ID])
    board = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(tmp_path / "run" / "summary.json"),
              "--test-set", VERSION, "--include-dev", "--out", str(board)])
    for text in ((tmp_path / "run" / "summary.json").read_text(), board.read_text()):
        for secret in [KEY.hex(), KEY.decode("latin-1"), json.dumps(KEY.decode("latin-1"))[1:-1],
                       *IDS, ANALYST_ID, str(ANSWER), WINDOW, SEED]:
            assert secret not in text


def test_run_and_grade_print_no_key_or_id(tmp_path, answering, capsys):
    d = _set(tmp_path)
    _run(d, tmp_path / "run")
    _grade(d, _replies([*IDS, ANALYST_ID]), tmp_path / "graded")
    out = capsys.readouterr()
    for secret in [KEY.hex(), KEY.decode("latin-1"), *IDS, ANALYST_ID, SEED]:
        assert secret not in out.out and secret not in out.err


def test_a_bad_key_fails_before_anything_is_written(tmp_path, answering, capsys):
    bad = bytes(range(100, 131))  # 31 bytes
    d = _set(tmp_path, key=bad)
    with pytest.raises(ValueError) as e:
        _run(d, tmp_path / "run")
    assert answering == []  # no model was called
    with pytest.raises(ValueError) as g:
        _grade(d, _replies(IDS), tmp_path / "graded")
    out = capsys.readouterr()
    for exc in (e, g):
        assert bad.hex() not in str(exc.value) and bad.decode("latin-1") not in str(exc.value)
    assert bad.hex() not in out.out + out.err
    for run in ("run", "graded"):
        assert not (tmp_path / run / "results.jsonl").exists()
        assert not (tmp_path / run / "summary.json").exists()


def test_old_summary_without_task_set_publishes(tmp_path):
    old = {"model": "claude-cli:opus", "track": "tool-use", "set": "test", "benchmark_version": "0.1.0",
           "tasks": 2, "score": 50.0, "by_area": {"bonds": 50.0}, "by_level": {"1": 50.0},
           "unparsed": 0, "misses_by_diagnosis": {"unexplained": 1}, "convention_misses": [],
           "cost_usd": 0.0, "run_date": "2026-01-02"}
    rundir = tmp_path / "old"
    rundir.mkdir()
    (rundir / "summary.json").write_text(json.dumps(old))
    (rundir / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
        {"id": "vb31-a", "score": 1.0, "parsed": True, "area": "bonds",
         "outputs": [{"name": "v", "correct": True, "got": 1.0, "want": 1.0, "diagnosis": None}],
         "meta": {}},
        {"id": "vb31-b", "score": 0.0, "parsed": True, "area": "bonds",
         "outputs": [{"name": "v", "correct": False, "got": 2.0, "want": 1.0, "diagnosis": None}],
         "meta": {}}]))
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"claude-cli:opus": {"name": "Claude Opus", "maker": "Anthropic"}}))
    board = tmp_path / "leaderboard.json"
    cli.main(["leaderboard", str(rundir / "summary.json"), "--test-set", "0.1", "--names", str(names),
              "--out", str(board)])
    (row,) = json.loads(board.read_text())["rows"]
    assert row == {**{k: v for k, v in old.items() if k != "by_level"}, "reasoning": "default",
                   "name": "Claude Opus", "maker": "Anthropic", "benchmark_version": "0.1",
                   "track": "analyst"}
    assert "task_set" not in row


def test_grade_and_run_agree(tmp_path, answering):
    d = _set(tmp_path)
    analyst_run = _run(d, tmp_path / "an-run", "plain:x", "analyst", "--effort", "low")
    analyst_grade = _grade(d, _replies([*IDS, ANALYST_ID]), tmp_path / "an-grade", model="other")
    assert analyst_run["task_set"] == analyst_grade["task_set"]
    assert analyst_run["reasoning"] != analyst_grade["reasoning"]
    # Documented gap: a closed-book grade zero-fills the analyst-only task that a closed-book run skips.
    cb_run = _run(d, tmp_path / "cb-run", "plain:x", "closed-book")
    cb_grade = _grade(d, _replies(IDS, "closed-book"), tmp_path / "cb-grade")
    assert cb_run["task_set"] == _expected(IDS)
    assert cb_grade["task_set"] == _expected([*IDS, ANALYST_ID]) != cb_run["task_set"]
