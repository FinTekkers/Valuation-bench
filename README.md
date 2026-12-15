# FinTekkers Valuation Bench

An AI benchmark for valuing financial products: bonds, equities and ETFs,
rates and FX, and options. It measures whether a model gets the **numbers**
right, and when it doesn't, **why** (which market convention it missed).

Status: being built. See [docs/design.md](docs/design.md).

## What's here (public)

- `schema/task.schema.json`: the task format.
- `tasks/dev/`: the public dev set, with answers.
- `src/valuation_bench/`: the grader and the run harness.

The scored test set and its answers live in a private repository and are
refreshed every quarter, so results can't be tuned to it.

## Running the checks

```sh
bash scripts/checks/install.sh
bash scripts/checks/test.sh
bash scripts/checks/lint.sh
```

## Licence

Code: Apache-2.0. Tasks and answers in this repository: CC BY 4.0.
