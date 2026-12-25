"""Generate a task set from every registered template.

    python -m valuation_bench.generate dev  --seed 1 --per-template 4 --out tasks/dev
    python -m valuation_bench.generate test --seed <secret> --per-template 16 \
        --out ../valuation-bench-private/tasks/test --answers ../valuation-bench-private/answers
    python -m valuation_bench.generate practice --out tasks/practice-fed-pnl --answers answers/practice-fed-pnl
    python -m valuation_bench.generate practice --kind options --out tasks/practice-options \
        --answers answers/practice-options
    python -m valuation_bench.generate practice --kind options-tier2 \
        --out tasks/practice-options-tier2 --answers answers/practice-options-tier2

The dev set embeds answers in each task file (and writes answers/ beside it);
the test set writes tasks without answers plus separate answer records. A practice set is the
Fed P&L analyst task on its published practice windows (--kind fed-pnl), or the tier 1 option
portfolio task on the frozen practice books (--kind options), or the tier 2 moves of those books
(--kind options-tier2): tasks without answers, answers beside them. The Fed P&L template
(PRACTICE_ONLY) is left out of the dev and test sets; the option portfolio tasks are never drawn
from a seed, and tier 1 joins a test set only from the scored books in `--books DIR` (a
directory outside the repo).
"""
from __future__ import annotations

import argparse
import itertools
from pathlib import Path

from .core import REGISTRY, generate, write_files, write_json
from .templates import load_all

# Templates that ship only as published practice windows, never in a generated dev or test set
# (adding one to a scored set is an owner call).
PRACTICE_ONLY = ("bonds.fed-pnl-analyst",)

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
                  if n not in PRACTICE_ONLY and (n.endswith(("-hard", "-chained", "-analyst")) or n in V02_FLOOR
                                                 or REGISTRY[n].area in ("equities", "rates-fx", "options")))


def build(seed: int, per_template: int, areas: list[str] | None = None, templates: list[str] | None = None,
          exclude: tuple[str, ...] = PRACTICE_ONLY):
    load_all()
    for name in sorted(REGISTRY):
        t = REGISTRY[name]
        if name in exclude:
            continue
        if areas and t.area not in areas:
            continue
        if templates is not None and name not in templates:
            continue
        for i in range(per_template):
            yield generate(t, seed, i)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("set", choices=["dev", "test", "practice"])
    p.add_argument("--seed", type=int, help="required for dev and test")
    p.add_argument("--per-template", type=int, default=4)
    p.add_argument("--area", action="append")
    p.add_argument("--suite", choices=["all", "v0.2"], default="all", help="v0.2: the v0.2 template set")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--answers", type=Path)
    p.add_argument("--kind", choices=["fed-pnl", "options", "options-tier2"], default="fed-pnl",
                   help="practice set: the Fed P&L windows, the tier 1 option books or their tier 2 moves")
    p.add_argument("--books", type=Path,
                   help="test set: a directory of scored option books, kept outside the repo")
    a = p.parse_args(argv)
    if a.books and a.set != "test":
        p.error("--books is only for the test set: scored books never go in a public set")
    if a.books and a.area and "options" not in a.area:
        p.error("--books holds option books: add --area options")
    answers_dir = a.answers or a.out.parent / "answers" / a.out.name
    if a.set == "practice" and a.kind == "options":
        from .templates import options_portfolio
        insts = options_portfolio.practice_instances()
    elif a.set == "practice" and a.kind == "options-tier2":
        from .templates import options_moves
        insts = options_moves.practice_instances()
    elif a.set == "practice":
        from .templates import fed_pnl_analyst
        insts = fed_pnl_analyst.practice_instances()
    elif a.seed is None:
        p.error(f"--seed is required for the {a.set} set")
    else:
        insts = build(a.seed, a.per_template, a.area, v02_templates() if a.suite == "v0.2" else None)
        if a.books:
            from .templates import options_portfolio
            insts = itertools.chain(insts, options_portfolio.scored_instances(a.books, a.seed))
    n = 0
    for inst in insts:
        write_json(a.out / f"{inst.id}.json", inst.task_json(with_answers=a.set == "dev"))
        write_json(answers_dir / f"{inst.id}.json", inst.answer_json())
        write_files(a.out, inst)
        n += 1
    print(f"wrote {n} tasks to {a.out} and answers to {answers_dir}")


if __name__ == "__main__":
    main()
