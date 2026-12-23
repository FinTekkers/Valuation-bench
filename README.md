# FinTekkers Valuation Bench

An AI benchmark for valuing financial products: bonds, equities and ETFs,
rates and FX, and options. It measures whether a model gets the **numbers**
right, and when it doesn't, **why** (which market convention it missed).

Status: being built. See [docs/design.md](docs/design.md).

## What's here (public)

- `schema/task.schema.json`: the task format.
- `tasks/dev/`: the public dev set, with answers.
- `tasks/practice-fed-pnl/`: the Fed P&L analyst practice tasks (answers in
  `answers/practice-fed-pnl/`): the Federal Reserve's Treasury portfolio profit
  and loss for 2011 to 2025 and four shorter windows, from raw public files.
- `src/valuation_bench/`: the grader and the run harness.

The scored test set and its answers live in a private repository and are
refreshed every quarter, so results can't be tuned to it.

Each run's `summary.json` carries a `task_set` fingerprint when its task
directory has a `set.key` and `set.version`, so leaderboard rows scored on the
same tasks can be paired (see [docs/testing-other-models.md](docs/testing-other-models.md)).
The private test set needs its own `set.key` and `set.version`, kept in the
private repository and never published.

## Testing a model

See [docs/testing-other-models.md](docs/testing-other-models.md): built-in adapters for
Anthropic, OpenAI and any OpenAI-compatible API (Gemini, Mistral, DeepSeek, local servers), or
export the prompts and grade replies from anything else.

## Running the checks

```sh
bash scripts/checks/install.sh
bash scripts/checks/test.sh
bash scripts/checks/lint.sh
```

## Licence

Code: Apache-2.0. Tasks and answers in this repository: CC BY 4.0.
