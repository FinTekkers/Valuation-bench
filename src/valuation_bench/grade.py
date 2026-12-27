"""Grade a model's answers for one task, and explain misses by convention.

The model must end its reply with one fenced ```json block holding
{"answers": {"<output name>": <number or "YYYY-MM-DD">, ...}}.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .core import Tolerance

FENCE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def extract_answers(reply: str) -> dict | None:
    """The last fenced json block's "answers" object, or None if absent/invalid."""
    blocks = FENCE.findall(reply or "")
    for raw in reversed(blocks):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("answers"), dict):
            return data["answers"]
    return None


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", "").rstrip("%")
        try:
            return float(s)
        except ValueError:
            return None
    return None


@dataclass
class OutputResult:
    name: str
    correct: bool
    got: object
    want: object
    diagnosis: str | None = None  # a convention variant the answer matched, else None
    diagnoses: list[str] = field(default_factory=list)  # every variant the answer matched, in order


@dataclass
class TaskResult:
    id: str
    score: float  # 1.0 when every output is correct, else 0.0
    parsed: bool
    outputs: list[OutputResult] = field(default_factory=list)


def grade(answer_record: dict, reply: str) -> TaskResult:
    """`answer_record` is an answers/*.json record (Instance.answer_json())."""
    got_all = extract_answers(reply)
    want_all = answer_record["answers"]
    tols = answer_record["tolerances"]
    units = answer_record["units"]
    variants = answer_record.get("variants", {})
    if got_all is None:
        return TaskResult(answer_record["id"], 0.0, False,
                          [OutputResult(n, False, None, w, "no-parseable-answer") for n, w in want_all.items()])
    results = []
    for name, want in want_all.items():
        got = got_all.get(name)
        tol = Tolerance(**tols[name])
        if isinstance(want, str):  # dates and labels: exact
            ok = isinstance(got, str) and got.strip() == want
            matched = []
            if not ok:
                matched = [v for v, alt in variants.items() if alt.get(name) == (got or "").strip()]
            results.append(OutputResult(name, ok, got, want, matched[0] if matched else None, matched))
            continue
        g = _num(got)
        ok = g is not None and tol.ok(g, want, units.get(name, ""))
        diag, matched = None, []
        if not ok and g is not None:
            matched = [vname for vname, alt in variants.items()
                       if isinstance(a := alt.get(name), (int, float)) and tol.ok(g, a, units.get(name, ""))]
            diag = matched[0] if matched else None
            if diag is None:
                # common scale slips: percent vs decimal, per 100 vs per 1
                for label, factor in (("scale-x100", 100.0), ("scale-÷100", 0.01)):
                    if tol.ok(g, want * factor, units.get(name, "")) or (
                        want != 0 and abs(g - want * factor) <= abs(want * factor) * 1e-4):
                        diag = label
                        break
        elif got is None:
            diag = "missing"
        results.append(OutputResult(name, ok, got, want, diag, matched))
    score = 1.0 if results and all(r.correct for r in results) else 0.0
    return TaskResult(answer_record["id"], score, True, results)
