"""The tier 1 option portfolio task: variants the grader names (metric 1), the practice set in
both kits (metric 4) and the public-data guardrail.

The practice set is tasks/practice-options (answers in answers/practice-options), regenerated with

    python -m valuation_bench.generate practice --kind options --out tasks/practice-options \\
        --answers answers/practice-options

Building a task values its book with both VB-18 engines and re-runs the answer engine for the
variants, about a minute a book, so each in-memory task is built once per session (`built`).
"""
import json
from functools import cache
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import core, generate, kits
from valuation_bench.american.inputs import load_book
from valuation_bench.cli import answers_for, load_dir, run_limits
from valuation_bench.grade import grade
from valuation_bench.prompt import render
from valuation_bench.templates import options_portfolio as T

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "tasks" / "practice-options"
ANSWERS = ROOT / "answers" / "practice-options"
DEC = T.MARKET_DIR / "camelot-2025-12-31.json"
RATES = ROOT / "tests" / "fixtures" / "options_portfolio" / "synthetic_rates_book.json"
AKAM_CALL = "akam_call_75_20270115"
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))


@cache
def built(path: Path) -> core.Instance:
    return T.instance_for(path, f"t-{path.stem}")


def _reply(answers: dict) -> str:
    return "```json\n" + json.dumps({"answers": answers}) + "\n```"


def _assert_named(record: dict, variant: str, output: str, first: bool) -> None:
    """A reply right everywhere but `output`, which holds the variant's value, is wrong there and
    diagnosed with the variant's name."""
    want, alt = record["answers"][output], record["variants"][variant][output]
    tol = core.Tolerance(**record["tolerances"][output])
    assert not tol.ok(alt, want, record["units"][output])  # outside tolerance
    res = grade(record, _reply({**record["answers"], output: alt}))
    out = {o.name: o for o in res.outputs}[output]
    assert not out.correct and variant in out.diagnoses
    assert [o.name for o in res.outputs if not o.correct] == [output]
    if first:
        assert out.diagnosis == variant


# --- metric 1: each variant is outside tolerance and named --------------------------------------

def test_akam_75_call_is_the_fund_written_short():
    book = load_book(DEC)
    pos = next(p for p in book.positions if T.position_key(p) == AKAM_CALL)
    assert pos.contracts < 0 and pos.contracts == -70
    row = next(r for r in json.loads(DEC.read_text())["rows"] if r["kind"] == "option"
               and r["ticker"] == "AKAM" and r["right"] == "call")
    assert row["position"] == "written"


@pytest.mark.parametrize("variant, path, output", [
    ("contracts_as_shares", DEC, f"{AKAM_CALL}.delta"),
    ("short_sign_lost", DEC, f"{AKAM_CALL}.delta"),  # the Akamai 75 call the fund wrote
    ("european_for_american", DEC, "cvx_call_130_20270115.implied_vol"),  # CVX pays dividends
    ("par_as_zero", RATES, "synr_call_100_20330916.implied_vol"),
])
def test_variant_named(variant, path, output):
    inst = built(path)
    if variant == "short_sign_lost":
        pos = next(p for p in load_book(path).positions if output.startswith(T.position_key(p)))
        assert pos.contracts < 0
    _assert_named(inst.answer_json(), variant, output, first=variant == "contracts_as_shares")


def test_variants_within_tolerance_are_dropped():
    """On the Camelot book every par_as_zero value is within tolerance (its rates move ~4 bp),
    and the Akamai call (no dividend) is the same European: neither may diagnose a miss."""
    inst = built(DEC)
    assert set(inst.variants) == set(T.VARIANT_NAMES) - {"par_as_zero"}
    assert not any(k.startswith(f"{AKAM_CALL}.") for k in inst.variants["european_for_american"])


def test_shipped_records_name_the_variants():
    tasks = load_dir(TASKS)
    records = answers_for(tasks, None, TASKS)
    rec = records["options-portfolio-practice-camelot-2025-12-31"]
    # a ÷100 scale slip too, but the named variant wins
    _assert_named(rec, "contracts_as_shares", f"{AKAM_CALL}.delta", first=True)
    _assert_named(rec, "short_sign_lost", f"{AKAM_CALL}.delta", first=True)
    _assert_named(rec, "european_for_american", "akam_put_75_20270115.implied_vol", first=True)


# --- metric 4: the practice set builds in both kits -------------------------------------------

PRACTICE = load_dir(TASKS)


def test_practice_set_is_the_books_that_pass_the_mix_rule():
    assert sorted(PRACTICE) == [f"options-portfolio-practice-{b}" for b in T.PRACTICE_BOOKS]
    with pytest.raises(T.BookError, match="every option is long and all are on SPY"):
        T.check_mix(load_book(T.MARKET_DIR / "zega-2026-10-31.json"))


@pytest.mark.parametrize("kit", list(kits.KITS))
@pytest.mark.parametrize("tid", sorted(PRACTICE))
def test_practice_builds(tid, kit):
    task = PRACTICE[tid]
    assert not list(VALIDATOR.iter_errors(task))
    assert task["tier"] == 1 and task["level"] == 3 and task["area"] == "options"
    assert task["limits"] == {"max_calls": 20, "timeout_s": 1200, "sandbox_s": 120}
    assert task["tracks"] == ["analyst"] and [f["name"] for f in task["files"]] == ["book.json"]
    assert all("answer" not in o for o in task["outputs"])
    prompt = render(task, "analyst", kit)
    q = task["question"]
    assert q in prompt
    for phrase in ("Every option is American", "Day count: ACT/365F",
                   "Neither kit has QuantLib", "bootstrap continuously compounded zero rates",
                   "every continuously compounded zero rate rises 1 bp (0.01%), implied vol held"):
        assert phrase in q, phrase
    for unit in ("implied vol in percent", "delta in shares", "gamma in shares per $1",
                 "vega in USD per vol point", "DV01 in USD per bp", "totals in USD"):
        assert unit in q, unit
    for o in task["outputs"]:
        assert f'"{o["name"]}" ({o["unit"]})' in prompt
    book = load_book(TASKS / "files" / tid / "book.json")
    T.check_mix(book)
    assert any(p.contracts > 0 for p in book.positions) and any(p.contracts < 0 for p in book.positions)
    assert len({p.ticker for p in book.positions}) == 2


@pytest.mark.parametrize("tid", sorted(PRACTICE))
def test_limits_reach_the_runner(tid):
    assert run_limits(PRACTICE[tid]) == {"max_calls": 20, "timeout": 1200, "sandbox_s": 120}


# --- guardrail: no scored book in a public set ------------------------------------------------

def test_every_committed_portfolio_book_is_a_practice_book():
    shipped = {p.read_bytes() for p in T.MARKET_DIR.glob("*-*-*.json")}
    found = 0
    for path in sorted((ROOT / "tasks").glob("*/*.json")):
        task = json.loads(path.read_text())
        if task.get("template") != T.NAME:
            continue
        found += 1
        assert (path.parent / "files" / task["id"] / "book.json").read_bytes() in shipped
    assert found == len(T.PRACTICE_BOOKS)


def test_scored_set_refuses_a_practice_book(tmp_path):
    (tmp_path / "b.json").write_bytes(DEC.read_bytes())
    with pytest.raises(T.BookError, match="shipped practice book"):
        T.scored_instances(tmp_path, 7)


def test_never_in_a_seeded_set(tmp_path):
    assert T.NAME not in generate.v02_templates() and T.NAME not in core.REGISTRY
    with pytest.raises(SystemExit):
        generate.main(["dev", "--seed", "1", "--books", str(tmp_path), "--out", str(tmp_path / "x")])
    assert not (tmp_path / "x").exists()


def test_practice_tasks_regenerate_identically(tmp_path):
    """The shipped practice tasks and answers are what the generator builds from the books today
    (offline: conftest refuses the network)."""
    out, answers = tmp_path / "tasks", tmp_path / "answers"
    generate.main(["practice", "--kind", "options", "--out", str(out), "--answers", str(answers)])
    for shipped, again in ((TASKS, out), (ANSWERS, answers)):
        mine = sorted(p.relative_to(shipped) for p in shipped.rglob("*") if p.is_file())
        assert mine == sorted(p.relative_to(again) for p in again.rglob("*") if p.is_file())
        for rel in mine:
            if (shipped / rel).read_bytes() != (again / rel).read_bytes():
                pytest.fail(f"{rel} differs when regenerated", pytrace=False)
