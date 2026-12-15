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

from .core import REGISTRY, generate, write_json
from .templates import load_all


def build(seed: int, per_template: int, areas: list[str] | None = None):
    load_all()
    for name in sorted(REGISTRY):
        t = REGISTRY[name]
        if areas and t.area not in areas:
            continue
        for i in range(per_template):
            yield generate(t, seed, i)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("set", choices=["dev", "test"])
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--per-template", type=int, default=4)
    p.add_argument("--area", action="append")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--answers", type=Path)
    a = p.parse_args(argv)
    answers_dir = a.answers or a.out.parent / "answers" / a.out.name
    n = 0
    for inst in build(a.seed, a.per_template, a.area):
        write_json(a.out / f"{inst.id}.json", inst.task_json(with_answers=a.set == "dev"))
        write_json(answers_dir / f"{inst.id}.json", inst.answer_json())
        n += 1
    print(f"wrote {n} tasks to {a.out} and answers to {answers_dir}")


if __name__ == "__main__":
    main()
