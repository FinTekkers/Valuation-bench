"""SOMA analyst templates: schema, two-way agreement, distinct variants, data files and hand anchors.

The FinTekkers pipeline (ledger Position/Search + valuation-service) is replayed from
tests/fixtures/soma_pipeline.json, so these tests run offline. To refresh it:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_soma_analyst.py
"""
import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench.core import REGISTRY, agree, generate, write_files
from valuation_bench.templates import load_all
from valuation_bench.templates import soma_analyst as S
from valuation_bench.templates.bonds import add_business_days
from valuation_bench.templates.bonds_hard import SIFMA
from valuation_bench.templates.chained import cpi_months, index_ratio

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
load_all()
TEMPLATES = ["bonds.soma-pnl-attribution-analyst", "bonds.soma-position-report-analyst"]
SEED, PER_TEMPLATE = 1, 3


@pytest.fixture(autouse=True)
def _replay(monkeypatch):
    if os.environ.get("VB_FINTEKKERS") != "record":
        monkeypatch.setenv("VB_FINTEKKERS", "replay")


@pytest.fixture(scope="module")
def instances():
    os.environ.setdefault("VB_FINTEKKERS", "replay")
    return {n: [generate(REGISTRY[n], SEED, i) for i in range(PER_TEMPLATE)] for n in TEMPLATES}


def test_two_bonds_analyst_templates():
    assert all(REGISTRY[n].area == "bonds" for n in TEMPLATES)


@pytest.mark.parametrize("name", TEMPLATES)
def test_instances_are_valid_and_checked(name, instances):
    firsts = set()
    for inst in instances[name]:
        agree(inst)
        for with_answers in (True, False):
            task = inst.task_json(with_answers)
            errors = list(VALIDATOR.iter_errors(task))
            assert not errors, errors[0].message
            assert "level" not in task
            assert task["tracks"] == ["analyst"]
        assert 8 <= len(inst.outputs) <= 25
        assert set(inst.answers) == {o.name for o in inst.outputs} == set(inst.check)
        tol = {o.name: o for o in inst.outputs}
        assert len(inst.variants) >= 5
        for vname, alt in inst.variants.items():
            assert re.fullmatch(r"[a-z0-9]+(-[a-zA-Z0-9+]+)*", vname), vname
            for k, v in alt.items():
                assert abs(v - inst.answers[k]) > tol[k].tolerance.allowance(inst.answers[k], tol[k].unit)
        firsts.add(json.dumps(inst.answers, sort_keys=True))
    assert len(firsts) == PER_TEMPLATE


@pytest.mark.parametrize("name", TEMPLATES)
def test_data_files_are_listed_small_and_written(name, instances, tmp_path):
    inst = instances[name][0]
    task = inst.task_json(False)
    names = [f["name"] for f in task["files"]]
    assert names == [f.name for f in inst.files] and len(set(names)) == len(names)
    assert sum(len(f.data) for f in inst.files) <= 300_000
    write_files(tmp_path, inst)
    for f in task["files"]:
        data = (tmp_path / "files" / inst.id / f["name"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == f["sha256"]
    # the holdings files are the NY Fed's rows, unchanged
    feed_files = [f for f in inst.files if f.name.startswith("soma_tsy_asof_")]
    for f in feed_files:
        w = date.fromisoformat(f.name[len("soma_tsy_asof_"):-5])
        for row in json.loads(f.data)["soma"]["holdings"]:
            assert row == S.feed(w)[row["cusip"]]


@pytest.mark.parametrize("name", TEMPLATES)
def test_generation_is_deterministic(name):
    a, b = generate(REGISTRY[name], SEED, 0), generate(REGISTRY[name], SEED, 0)
    assert a.task_json(True) == b.task_json(True)
    assert [f.data for f in a.files] == [f.data for f in b.files]


def test_position_report_covers_every_bucket(instances):
    for inst in instances["bonds.soma-position-report-analyst"]:
        a = inst.answers
        buckets = a["market_value_bills"] + a["market_value_notes_bonds"] + a["market_value_tips"] + a["market_value_frns"]
        assert buckets == pytest.approx(a["total_market_value"], rel=1e-12)
        assert all(a[b] > 0 for b in S.BUCKET.values())
        assert a["book_dv01"] / 1e-4 == pytest.approx(
            a["mv_weighted_modified_duration"] * (a["total_market_value"] - a["market_value_frns"]), rel=1e-12)
        assert "clean-not-dirty" in inst.variants and "ignore-index-ratio" in inst.variants
        assert "fed-published-inflation-compensation" in inst.variants


def test_pnl_attribution_identity_and_buckets(instances):
    for inst in instances["bonds.soma-pnl-attribution-analyst"]:
        for got in (inst.answers, inst.check):
            parts = (got["price_effect"] + got["accrual_income"] + got["inflation_accretion"] + got["purchases"]
                     - got["runoff"] - got["coupons_received"])
            assert got["change_in_market_value"] == pytest.approx(parts, abs=1.0)
            assert abs(got["residual"]) < 1.0
        assert inst.answers["runoff"] > 0 and inst.answers["purchases"] > 0
        assert inst.answers["inflation_accretion"] != 0


def test_pnl_attribution_by_hand():
    """A three-line book: a note paying a coupon in the week, a bill that matures, a new TIPS line."""
    w1, w2 = date(2026, 11, 10), date(2026, 11, 18)
    l1 = {"N": {"kind": "nb", "par": 1e9, "clean": 99.0, "a100": 2.0, "ratio": 1.0, "mv": 1e9 * 1.01},
          "B": {"kind": "bill", "par": 5e8, "clean": 99.9, "a100": 0.0, "ratio": 1.0, "mv": 5e8 * 0.999}}
    l2 = {"N": {"kind": "nb", "par": 1e9, "clean": 99.5, "a100": 0.1, "ratio": 1.0, "mv": 1e9 * 0.996},
          "T": {"kind": "tips", "par": 2e8, "clean": 98.0, "a100": 0.5, "ratio": 1.25, "mv": 2e8 * 1.25 * 0.985}}
    rows = {"N": {"maturityDate": "2030-11-15", "coupon": "4.000"}, "B": {"maturityDate": "2026-11-12", "coupon": ""},
            "T": {"maturityDate": "2034-01-15", "coupon": "1.000"}}
    real_feed = S.feed
    try:
        S.feed = lambda w: {c: r for c, r in rows.items() if c in (l1 if w == w1 else l2)}
        att = S.attribution(w1, w2, l1, l2, S.coupon_in)
    finally:
        S.feed = real_feed
    # note: price 1e9 x 0.5% = 5,000,000; accrual (0.1 - 2.0 + 2.0)% = 1,000,000; coupon 2% = 20,000,000
    # bill: pull to par 5e8 x 0.1% = 500,000, run-off 5e8; TIPS: purchase 2e8 x 1.25 x 98.5% = 246,250,000
    assert att["price_effect"] == pytest.approx(5_500_000)
    assert att["accrual_income"] == pytest.approx(1_000_000)
    assert att["coupons_received"] == pytest.approx(20_000_000)
    assert att["runoff"] == pytest.approx(5e8)
    assert att["purchases"] == pytest.approx(246_250_000)
    assert att["inflation_accretion"] == 0
    assert att["residual"] == pytest.approx(0, abs=1e-6)


def test_anchor_ny_fed_published_inflation_compensation():
    """Hand anchor (published): the NY Fed's inflationCompensation column is par x (index ratio - 1)
    with Treasury's index ratio for the next business day after the as-of date (T+1:
    12 Nov after 10 Nov, 27 Nov after 25 Nov) (BLS CPI-U NSA, FiscalData
    ref_cpi_on_dated_date). Our index-ratio code reproduces every TIPS line of all three weeks to the
    cent, and the as-of-date ratio the reports use differs from it."""
    n = 0
    for w in S.WEEKS:
        for c, row in S.feed(w).items():
            if row["securityType"] != "TIPS":
                continue
            par, published = float(row["parValue"]), float(row["inflationCompensation"])
            base = float(S.tips_records()[c]["ref_cpi_on_dated_date"])
            assert par * (index_ratio(add_business_days(w, 1, SIFMA), S.cpi(), base) - 1) == pytest.approx(published, abs=0.01)
            assert S.own_line(w, row, need_md=False)["ic"] != pytest.approx(published, abs=1.0)
            n += 1
    assert n == 49 * 3


def test_anchor_fiscaldata_index_ratio_on_issue_date():
    """Hand anchor (published): FiscalData's index_ratio_on_issue_date for TIPS issued since April 2024
    equals ref CPI(issue date) / ref CPI(dated date), rounded to 5 places (31 CFR 356 App. B)."""
    n = 0
    for rec in S.tips_records().values():
        issue = date.fromisoformat(rec["issue_date"])
        if issue < date(2024, 4, 1) or rec["index_ratio_on_issue_date"] in ("", "null") or \
                any(m not in S.cpi() for m in cpi_months(issue)):  # BLS published no October 2025 CPI
            continue
        ratio = index_ratio(issue, S.cpi(), float(rec["ref_cpi_on_dated_date"]))
        assert ratio == pytest.approx(float(rec["index_ratio_on_issue_date"]), abs=5e-6)
        n += 1
    assert n >= 3


def test_anchor_note_accrued_by_hand():
    """912810QW1, 3% of 15 May 2042, on 18 Nov 2026: 3 of 181 days (15 Nov 2026 - 15 May 2027) of a 1.5
    coupon = 0.0248618785 per 100; FedInvest Sell 75.15625 that day."""
    row = S.feed(date(2026, 11, 18))["912810QW1"]
    x = S.own_line(date(2026, 11, 18), row)
    assert x["a100"] == pytest.approx(1.5 * 3 / 181, abs=1e-12)
    assert x["clean"] == 75.15625
    assert x["mv"] == pytest.approx(float(row["parValue"]) * (75.15625 + 1.5 * 3 / 181) / 100, rel=1e-15)


def test_pipeline_fixture_covers_the_universe_and_names_its_routes():
    for w in S.WEEKS:
        p = S.pipeline(w)
        held = {c for c in S.universe() if c in S.feed(w)}
        assert set(p) == held
        assert all(v[5] in ("L", "V") for v in p.values())
        # every FRN needs valuation-service directly: the ledger returns no MARKET_VALUE for one
        assert all(p[c][5] == "V" for c in held if S.feed(w)[c]["securityType"] == "FRNs")


def test_cpi_file_holds_only_published_months():
    text = S.cpi_text(date(2026, 11, 10))
    assert "\t2026\tM09\t" in text and "\t2026\tM10\t" not in text
    assert "\t2025\tM10\t           -\tX" in text  # BLS's missing October 2025, as published
    assert "\t2026\tM10\t" in S.cpi_text(date(2026, 11, 18))
