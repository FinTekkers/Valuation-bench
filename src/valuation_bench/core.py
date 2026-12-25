"""Core contract: tasks, templates, two-way answers and tolerances.

A *template* turns a seeded RNG into one task instance. It computes every
answer twice, by two independent methods (e.g. our closed form and QuantLib,
or two different algorithms). An instance is kept only when both agree within
a tenth of the output's tolerance; otherwise the generator rejects it and
draws again. A template may also list *convention variants*: what the answer
would be under a common wrong convention, used by the grader to explain a miss.
"""
from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

AREAS = ("bonds", "equities", "rates-fx", "options")


@dataclass(frozen=True)
class Tolerance:
    kind: str  # "absolute" | "relative" | "bp" (value in basis points of a % or decimal rate)
    value: float
    floor: float = 0.0  # an absolute minimum allowance, e.g. for a relative tolerance near zero

    def ok(self, got: float, want: float, unit: str = "") -> bool:
        return abs(got - want) <= self.allowance(want, unit)

    def allowance(self, want: float, unit: str = "") -> float:
        return max(self._allowance(want, unit), self.floor)

    def _allowance(self, want: float, unit: str) -> float:
        if self.kind == "absolute":
            return self.value
        if self.kind == "relative":
            return abs(want) * self.value
        if self.kind == "bp":
            # a bp tolerance on a value quoted in percent is value/100; on a decimal rate value/10000
            return self.value / 100 if unit == "%" else self.value / 10000
        raise ValueError(f"unknown tolerance kind {self.kind!r}")

    def to_json(self) -> dict:
        d = {"kind": self.kind, "value": self.value}
        if self.floor:
            d["floor"] = self.floor
        return d


@dataclass(frozen=True)
class Output:
    name: str  # snake_case key the model must return
    unit: str  # e.g. "%", "USD", "per 100 face", "date", "years"
    tolerance: Tolerance
    description: str = ""


@dataclass(frozen=True)
class DataFile:
    """A raw input file an analyst-track task ships (tasks/<set>/files/<id>/<name>)."""

    name: str
    content: str | bytes
    description: str = ""

    @property
    def data(self) -> bytes:
        return self.content.encode() if isinstance(self.content, str) else self.content


@dataclass
class Instance:
    """One generated task with its answers (never shipped together in the test set)."""

    id: str
    area: str
    level: int
    template: str
    instrument: dict
    market: dict
    question: str
    outputs: list[Output]
    answers: dict[str, float | str]
    check: dict[str, float | str]  # the second, independent computation
    variants: dict[str, dict[str, float | str]] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)  # how the answers were computed
    tracks: list[str] = field(default_factory=list)  # empty: both tracks; data tasks: ["analyst"]
    files: list[DataFile] = field(default_factory=list)  # raw data files (analyst track)
    limits: dict | None = None  # run limits (max_calls, timeout_s, sandbox_s); None: the defaults
    tier: int | None = None  # 1 risk of one book, 2 prices move, 3 a book with a life; None: untiered

    def task_json(self, with_answers: bool) -> dict:
        outs = []
        for o in self.outputs:
            d = {"name": o.name, "unit": o.unit, "tolerance": o.tolerance.to_json()}
            if o.description:
                d["description"] = o.description
            if with_answers:
                d["answer"] = self.answers[o.name]
            outs.append(d)
        d = {
            "id": self.id,
            "area": self.area,
            "level": self.level,
            "template": self.template,
            "instrument": self.instrument,
            "market": self.market,
            "question": self.question,
            "outputs": outs,
        }
        if self.tracks:
            d["tracks"] = list(self.tracks)
        if self.files:
            d["files"] = [{"name": f.name, **({"description": f.description} if f.description else {}),
                           "sha256": hashlib.sha256(f.data).hexdigest()} for f in self.files]
        if self.limits:
            d["limits"] = dict(self.limits)
        if self.tier is not None:
            d["tier"] = self.tier
        return d

    def answer_json(self) -> dict:
        return {
            "id": self.id,
            "answers": self.answers,
            "check": self.check,
            "variants": self.variants,
            "sources": self.sources,
            "tolerances": {o.name: o.tolerance.to_json() for o in self.outputs},
            "units": {o.name: o.unit for o in self.outputs},
        }


class Disagreement(Exception):
    """The two computations disagree: reject this draw."""


def agree(inst: Instance) -> None:
    """Raise Disagreement unless every answer matches its check within tolerance/10."""
    for o in inst.outputs:
        a, b = inst.answers[o.name], inst.check[o.name]
        if isinstance(a, str) or isinstance(b, str):
            if a != b:
                raise Disagreement(f"{inst.id} {o.name}: {a!r} vs {b!r}")
            continue
        if abs(a - b) > o.tolerance.allowance(a, o.unit) / 10:
            raise Disagreement(f"{inst.id} {o.name}: {a} vs {b}")


@dataclass(frozen=True)
class Template:
    name: str  # e.g. "bonds.accrued-interest"
    area: str
    level: int
    build: Callable[[random.Random, str], Instance]  # (rng, instance id) -> Instance
    description: str = ""


REGISTRY: dict[str, Template] = {}


def register(t: Template) -> Template:
    if t.area not in AREAS:
        raise ValueError(f"{t.name}: unknown area {t.area}")
    if t.name in REGISTRY:
        raise ValueError(f"duplicate template {t.name}")
    REGISTRY[t.name] = t
    return t


def generate(template: Template, seed: int, idx: int, max_tries: int = 50) -> Instance:
    """A checked instance of `template`, deterministic in (seed, idx)."""
    rejected: list[str] = []
    for attempt in range(max_tries):
        rng = random.Random(f"{template.name}|{seed}|{idx}|{attempt}")
        try:  # a build may reject its own draw by raising Disagreement too
            inst = template.build(rng, f"{template.name.replace('.', '-')}-{seed}-{idx:03d}")
            agree(inst)
            return inst
        except Disagreement as exc:
            rejected.append(str(exc))
            continue
    raise RuntimeError(f"{template.name}: no agreeing instance after {max_tries} tries; last: {rejected[-1:]}")


def write_files(task_dir: Path, inst: Instance) -> None:
    """Write an instance's data files to <task_dir>/files/<id>/."""
    for f in inst.files:
        p = task_dir / "files" / inst.id / f.name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(f.data)


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")
