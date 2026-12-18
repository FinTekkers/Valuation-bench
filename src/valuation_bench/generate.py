"""Generate a task set from every registered template.

    python -m valuation_bench.generate dev  --seed 1 --per-template 4 --out tasks/dev
    python -m valuation_bench.generate test --seed <secret> --per-template 16 \
        --out ../valuation-bench-private/tasks/test --answers ../valuation-bench-private/answers

The dev set embeds answers in each task file (and writes answers/ beside it);
the test set writes tasks without answers plus separate answer records.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from .core import REGISTRY, generate, write_files, write_json
from .templates import load_all

# The v0.2 set: the hard and chained bond templates, a floor of v0.1 bond templates, the analyst
# data tasks (raw files in, a report out), and every v0.1 equities, rates-fx and options template
# (owner, 18 Dec 2026: v0.2 keeps all four areas).
V02_FLOOR = ("bonds.accrued-interest", "bonds.tbill-yields", "bonds.price-from-yield",
             "bonds.yield-and-risk", "bonds.tips-inflation", "bonds.treasury-32nds")


def v02_templates() -> list[str]:
    """v0.2: the new hard, chained and analyst templates, the v0.1 bond floor, and every v0.1
    equities, rates-fx and options template (owner, 18 Dec: v0.2 keeps all areas)."""
    load_all()
    return sorted(n for n in REGISTRY
                  if n.endswith(("-hard", "-chained", "-analyst")) or n in V02_FLOOR
                  or REGISTRY[n].area in ("equities", "rates-fx", "options"))


def build(seed: int, per_template: int, areas: list[str] | None = None, templates: list[str] | None = None):
    load_all()
    for name in sorted(REGISTRY):
        t = REGISTRY[name]
        if areas and t.area not in areas:
            continue
        if templates is not None and name not in templates:
            continue
        for i in range(per_template):
            yield generate(t, seed, i)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("set", choices=["dev", "test"])
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--per-template", type=int, default=4)
    p.add_argument("--area", action="append")
    p.add_argument("--suite", choices=["all", "v0.2"], default="all", help="v0.2: the v0.2 template set")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--answers", type=Path)
    a = p.parse_args(argv)
    answers_dir = a.answers or a.out.parent / "answers" / a.out.name
    n = 0
    for inst in build(a.seed, a.per_template, a.area, v02_templates() if a.suite == "v0.2" else None):
        write_json(a.out / f"{inst.id}.json", inst.task_json(with_answers=a.set == "dev"))
        write_json(answers_dir / f"{inst.id}.json", inst.answer_json())
        write_files(a.out, inst)
        n += 1
    print(f"wrote {n} tasks to {a.out} and answers to {answers_dir}")


if __name__ == "__main__":
    main()
