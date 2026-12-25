"""Metric 1: each engine matches every case of QuantLib's American option anchor table
(`anchors.SOURCE`) within that table's tolerance. `book.build_book` runs the same check first;
see test_american_book for the build refusing when it fails."""
import pytest

from valuation_bench.american import anchors, engine_crr, engine_ql


def test_anchor_table_and_tolerances_unchanged():
    assert anchors.fingerprint() == anchors.ANCHOR_SHA256
    assert anchors.TOLERANCE == 8.0e-2
    assert len(anchors.CASES) == 47


@pytest.mark.parametrize("engine", [engine_ql, engine_crr], ids=["ql", "crr"])
def test_each_engine_matches_quantlib_anchor_table(engine):
    assert anchors.check_anchors((engine,)) == []


def test_changed_table_fails_every_engine(monkeypatch):
    monkeypatch.setattr(anchors, "TOLERANCE", 1.0)
    failures = anchors.check_anchors((engine_crr,))
    assert len(failures) == 1 and "changed" in failures[0]
