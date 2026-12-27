"""Kits: both kits get the same task, results record the kit and package version, old rows read
as plain, and nothing a model or visitor sees leaks an answer or a banned field name.

No model is called and no sandbox starts here (tests/sandbox/test_kit_sandbox.py runs the real kits).
Only the public practice sets are read.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tomllib
from pathlib import Path

import pytest

from valuation_bench import adapters, cli, kits, sandbox
from valuation_bench.prompt import render

ROOT = Path(__file__).resolve().parent.parent
PRACTICE = ("dev", "dev-v0.2", "practice-fed-pnl")
BANNED = "weighted_average_purchase_price"
GOLDEN = ROOT / "tests" / "fixtures" / "prompts_analyst_dev_v0.2.sha256.json"
FED, DEV = "fed-pnl-2011-2025", "bonds-accrued-interest-2027-000"
FAKE_VERSION = "1.1.146"


def _practice_tasks() -> list[dict]:
    return [t for d in PRACTICE for t in cli.load_dir(ROOT / "tasks" / d).values()]


def _lm_specs(specs: list[str]) -> list[str]:
    return [s for s in specs if s.replace("_", "-").startswith(kits.LEDGER_MODELS_DIST)]


# Guardrail: a minimum version only, never an upper bound or exact version.

def test_ledger_models_is_declared_as_a_minimum_only():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    specs = [s for group in project["optional-dependencies"].values() for s in group]
    specs = _lm_specs(specs + project["dependencies"]) + _lm_specs(list(kits.LEDGER_MODELS.packages))
    assert len(specs) >= 3
    for spec in specs:
        assert not any(op in spec for op in ("<", "==", "~=", "!=", ",")), spec
        assert spec.replace(" ", "") == f"{kits.LEDGER_MODELS_DIST}>={kits.LEDGER_MODELS_MIN}", spec


def test_kit_of_reads_a_row_without_kit_as_plain():
    assert kits.kit_of({}) == "plain"
    assert kits.kit_of({"kit": "ledger-models"}) == "ledger-models"
    with pytest.raises(ValueError):
        kits.get("bogus")
    assert kits.vtuple("1.1.146") > kits.vtuple("1.1.77") > kits.vtuple("1.1.9")


# Metric 2: the same task under either kit; only the kit wording differs.

def test_plain_prompts_are_unchanged(capsys):
    golden = json.loads(GOLDEN.read_text())
    for extra in ([], ["--kit", "plain"]):
        cli.main(["prompts", "--tasks", str(ROOT / "tasks" / "dev-v0.2"), "--track", "analyst", *extra])
        out = capsys.readouterr().out
        got = {json.loads(line)["id"]: hashlib.sha256(line.encode()).hexdigest()
               for line in out.splitlines()}
        assert got == golden["prompts"]
        assert hashlib.sha256(out.encode()).hexdigest() == golden["all_sha256"]
    assert adapters.tool_desc("plain") == adapters.TOOL_DESC == (
        "Run Python 3 code (numpy available, no internet, no finance libraries). Returns stdout/stderr.")


def test_render_differs_between_kits_only_by_the_rule():
    plain, lm = kits.PLAIN, kits.LEDGER_MODELS
    tasks = _practice_tasks()
    assert len(tasks) > 200
    for t in tasks:
        public = cli._public(t)
        for track in cli.task_tracks(t):
            p, q = render(public, track, "plain"), render(public, track, "ledger-models")
            if track == "analyst":
                assert p.count(plain.rule) == 1 and q.count(lm.rule) == 1, t["id"]
                assert q.replace(lm.rule, plain.rule) == p, t["id"]
            else:
                assert p == q, t["id"]


def test_no_kit_text_names_the_banned_field(capsys):
    for k in kits.KITS.values():
        assert BANNED not in k.rule and BANNED not in k.tool_desc
        assert BANNED not in adapters.tool_desc(k.name)
        for t in _practice_tasks():
            for track in cli.task_tracks(t):
                assert BANNED not in render(cli._public(t), track, k.name), t["id"]
    for d in PRACTICE:
        cli.main(["prompts", "--tasks", str(ROOT / "tasks" / d), "--kit", "ledger-models"])
        out = capsys.readouterr().out
        assert out.count('"prompt"') > 0 and BANNED not in out


@pytest.fixture
def mixed(tmp_path):
    """A fed-pnl practice task (own limits, data files) and a dev-v0.2 data task, with answers."""
    tdir, adir = tmp_path / "tasks" / "mixed", tmp_path / "answers-mixed"
    adir.mkdir(parents=True)
    for d, tid in (("practice-fed-pnl", FED), ("dev-v0.2", DEV)):
        if (ROOT / "tasks" / d / "files" / tid).is_dir():
            shutil.copytree(ROOT / "tasks" / d / "files" / tid, tdir / "files" / tid)
        shutil.copy(ROOT / "tasks" / d / f"{tid}.json", tdir / f"{tid}.json")
        shutil.copy(ROOT / "answers" / d / f"{tid}.json", adir / f"{tid}.json")
    return tdir, adir


def _stub_run(monkeypatch, tmp_path, tdir, adir, kit, out_name=None, version=FAKE_VERSION):
    """cli run under `kit` with a stub adapter; returns (out dir, what each task's call saw)."""
    monkeypatch.setattr(sandbox, "prepare", lambda k: version if k.dist else None)
    seen = {}

    def record(adapter, prompt, track, workdir=None, **kw):
        files = {p.name: p.read_bytes() for p in sorted(Path(workdir).iterdir())} if workdir else {}
        tid = FED if "SOMA" in prompt else DEV
        seen[tid] = {"prompt": prompt, "files": files, "kw": kw}
        return "no answer", {}

    monkeypatch.setattr(adapters, "run", record)
    out = tmp_path / (out_name or f"run-{kit}")
    cli.main(["run", "--tasks", str(tdir), "--answers", str(adir), "--adapter", "x:y",
              "--track", "analyst", "--kit", kit, "--set", "dev", "--out", str(out)])
    return out, seen


def test_both_kits_get_the_same_files_question_and_limits(monkeypatch, tmp_path, mixed):
    tdir, adir = mixed
    _, plain = _stub_run(monkeypatch, tmp_path, tdir, adir, "plain")
    _, lm = _stub_run(monkeypatch, tmp_path, tdir, adir, "ledger-models")
    assert set(plain) == set(lm) == {FED, DEV}
    assert plain[FED]["files"] and plain[FED]["kw"]["timeout"] == 3600
    for tid in plain:
        assert plain[tid]["kw"].pop("kit") == "plain" and lm[tid]["kw"].pop("kit") == "ledger-models"
        assert plain[tid]["kw"] == lm[tid]["kw"], tid
        assert plain[tid]["files"] == lm[tid]["files"], tid
        assert lm[tid]["prompt"].replace(kits.LEDGER_MODELS.rule, kits.PLAIN.rule) == plain[tid]["prompt"]
        assert BANNED not in lm[tid]["prompt"]


# Metric 4: summary.json and its leaderboard row record kit and the package version.

@pytest.mark.parametrize("kit,version", [("plain", None), ("ledger-models", FAKE_VERSION)])
def test_summary_and_row_record_kit_and_version(monkeypatch, tmp_path, mixed, kit, version):
    tdir, adir = mixed
    out, _ = _stub_run(monkeypatch, tmp_path, tdir, adir, kit)
    summary = json.loads((out / "summary.json").read_text())
    assert summary["kit"] == kit and "ledger_models_version" in summary
    assert summary["ledger_models_version"] == version
    for line in (out / "replies.jsonl").read_text().splitlines():
        r = json.loads(line)
        assert (r["kit"], r["ledger_models_version"]) == (kit, version)
    board = tmp_path / "board.json"
    cli.main(["leaderboard", str(out / "summary.json"), "--include-dev", "--test-set", "0.2",
              "--out", str(board)])
    row = json.loads(board.read_text())["rows"][0]
    assert row["kit"] == kit and "ledger_models_version" in row and row["ledger_models_version"] == version


def test_resume_is_refused_when_the_version_or_kit_changed(monkeypatch, tmp_path, mixed):
    tdir, adir = mixed
    out = tmp_path / "run"
    out.mkdir()
    (out / "replies.jsonl").write_text(json.dumps({
        "id": DEV, "track": "analyst", "adapter": "x:y", "kit": "ledger-models",
        "ledger_models_version": "1.1.80", "reply": "", "meta": {}}) + "\n")
    with pytest.raises(SystemExit, match="1.1.80"):
        _stub_run(monkeypatch, tmp_path, tdir, adir, "ledger-models", "run", version="1.1.82")
    with pytest.raises(SystemExit, match="kit ledger-models"):
        _stub_run(monkeypatch, tmp_path, tdir, adir, "plain", "run")
    assert not (out / "summary.json").exists()
    _, seen = _stub_run(monkeypatch, tmp_path, tdir, adir, "ledger-models", "run", version="1.1.80")
    assert set(seen) == {FED}  # the same version resumes: only the unanswered task runs
    assert json.loads((out / "summary.json").read_text())["ledger_models_version"] == "1.1.80"


def test_a_reply_from_before_kits_resumes_as_plain(monkeypatch, tmp_path, mixed):
    tdir, adir = mixed
    out = tmp_path / "run"
    out.mkdir()
    (out / "replies.jsonl").write_text(json.dumps({
        "id": DEV, "track": "analyst", "adapter": "x:y", "reply": "", "meta": {}}) + "\n")
    with pytest.raises(SystemExit, match="kit plain"):
        _stub_run(monkeypatch, tmp_path, tdir, adir, "ledger-models", "run")
    _, seen = _stub_run(monkeypatch, tmp_path, tdir, adir, "plain", "run")
    assert set(seen) == {FED}


def test_kit_flags_are_checked(tmp_path, capsys):
    base = ["run", "--tasks", str(tmp_path), "--adapter", "x:y", "--out", str(tmp_path / "o")]
    for bad in (["--track", "closed-book", "--kit", "ledger-models"], ["--track", "analyst", "--kit", "bogus"]):
        with pytest.raises(SystemExit) as e:
            cli.main(base + bad)
        assert e.value.code == 2
    graded = ["grade", "--tasks", str(tmp_path), "--replies", str(tmp_path / "r"), "--model", "m",
              "--out", str(tmp_path / "g")]
    for bad in (["--kit", "ledger-models"], ["--ledger-models-version", "1.1.80"]):
        with pytest.raises(SystemExit) as e:
            cli.main(graded + bad)
        assert e.value.code == 2


def test_grade_records_the_kit(tmp_path):
    tdir = tmp_path / "tasks" / "dev"
    tdir.mkdir(parents=True)
    shutil.copy(ROOT / "tasks" / "dev-v0.2" / f"{DEV}.json", tdir / f"{DEV}.json")
    replies = tmp_path / "replies.jsonl"
    replies.write_text(json.dumps({"id": DEV, "track": "analyst", "reply": ""}) + "\n")
    args = ["grade", "--tasks", str(tdir), "--answers", str(ROOT / "answers" / "dev-v0.2"),
            "--replies", str(replies), "--model", "m"]
    cli.main(args + ["--out", str(tmp_path / "a")])
    cli.main(args + ["--out", str(tmp_path / "b"), "--kit", "ledger-models", "--ledger-models-version", "1.1.90"])
    a = json.loads((tmp_path / "a" / "summary.json").read_text())
    b = json.loads((tmp_path / "b" / "summary.json").read_text())
    assert (a["kit"], a["ledger_models_version"]) == ("plain", None)
    assert (b["kit"], b["ledger_models_version"]) == ("ledger-models", "1.1.90")


# Metric 5: leaderboard rows from before kits existed keep everything but their recomputed
# scores, and read as plain.

def test_leaderboard_rows_rescore_and_read_as_plain(tmp_path):
    board = json.loads((ROOT / "results" / "leaderboard.json").read_text())
    old = [r for r in board["rows"] if "kit" not in r]
    assert len(old) == 9
    paths = []
    for i, row in enumerate(old):
        d = tmp_path / f"r{i}"
        d.mkdir()
        (d / "summary.json").write_text(json.dumps(row, indent=2) + "\n")
        (d / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
            {"id": f"vb31-{i}-a", "score": 1.0, "parsed": True, "area": "bonds",
             "outputs": [{"name": "v", "correct": True, "got": 1.0, "want": 1.0,
                              "diagnosis": None}], "meta": {}},
            {"id": f"vb31-{i}-b", "score": 0.0, "parsed": True, "area": "bonds",
             "outputs": [{"name": "v", "correct": False, "got": 2.0, "want": 1.0,
                              "diagnosis": None}], "meta": {}})))
        paths.append(str(d / "summary.json"))
    out = tmp_path / "board.json"
    cli.main(["leaderboard", *paths, "--include-dev", "--test-set", board["version"], "--out", str(out)])
    rebuilt = json.loads(out.read_text())["rows"]
    # scores come from the saved results now; the rebuild still renames v0.1 "tool-use" to "analyst".
    assert [(r["model"], r["track"], r["score"], r["by_area"]) for r in rebuilt] == [
        (r["model"], cli.track_of(r["track"]), 50.0, {"bonds": 50.0}) for r in old]
    for r, w in zip(rebuilt, old):
        assert {k: v for k, v in r.items() if k not in ("score", "by_area", "track")} == {
            k: v for k, v in w.items() if k not in ("score", "by_area", "track")}
    assert all("kit" not in r and kits.kit_of(r) == "plain" for r in rebuilt)


# Metric 3: the docs bundle holds no practice task's expected answer figure.

def _sig_digits(s: str) -> int:
    """Digits between the first and last non-zero one: 100.0 and 178000 have 1 and 3."""
    return len(s.lstrip("-").replace(",", "").replace(".", "").strip("0"))


def answer_figures(value: float) -> set[str]:
    """The ways a report could print `value`: at 0 and 2 decimals, with and without thousands
    commas, for |value| >= 1000; and at 2, 3 and 4 decimals (trailing zeros dropped) and as
    written in the answers file, for any value. Only strings with 4 or more significant digits
    are kept: shorter figures (e.g. 144 days, 1.78) turn up in any document by chance, so they
    are a known limit of this check. Date answers are not checked for the same reason."""
    out = {repr(value)}
    if abs(value) >= 1000:
        out |= {f"{value:.0f}", f"{value:.2f}", f"{value:,.0f}", f"{value:,.2f}"}
    for places in (2, 3, 4):
        s = f"{value:.{places}f}"
        out.add(s.rstrip("0").rstrip(".") if "." in s else s)
    return {s for s in out if _sig_digits(s) >= 4}


def test_docs_bundle_holds_no_answer_figure():
    docs = kits.LEDGER_MODELS.docs
    files = [p for p in docs.rglob("*") if p.is_file()]
    assert len(files) > 100 and (docs / "SOURCE").is_file()
    text = {p: p.read_text(errors="replace") for p in files}
    figures = set()
    for d in PRACTICE:
        for a in cli.answers_for(cli.load_dir(ROOT / "tasks" / d), None, ROOT / "tasks" / d).values():
            for v in a["answers"].values():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    figures |= answer_figures(float(v))
    assert len(figures) > 500
    pattern = re.compile(r"(?<![\d.,])(?:" + "|".join(map(re.escape, sorted(figures))) + r")(?![\d])")
    hits = [f"{p.relative_to(docs)}" for p, t in text.items() if pattern.search(t)]
    assert not hits, f"answer figures found in: {hits[:10]}"  # names files only, never the figure


def test_answer_figures_covers_small_figures():
    assert {"4.3271", "4.327"} <= answer_figures(4.3271)
    assert {"98.765", "98.77"} <= answer_figures(98.765)
    assert "1,234,567.89" in answer_figures(1234567.891)
    assert answer_figures(1.78) == set() and answer_figures(100.0) == set()


# Guardrail 4 and the owner's ruling: the methodology page names no private detail.

def test_methodology_page():
    lines = (ROOT / "docs" / "site" / "methodology-page.md").read_text().splitlines()
    body = "\n".join(lines[3:])  # below line 3, which states the page's own rule
    for word in ("private", "hidden", "window", "seed", "subset"):
        assert word not in body.lower(), word
    assert "Plain" in body and "Ledger-models" in body and "Fed P&L" in body
    assert "same test set and task count" in body
