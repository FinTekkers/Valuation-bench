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
- `tasks/practice-options/`: the tier 1 option portfolio practice tasks (answers
  in `answers/practice-options/`): implied vol, delta, gamma, vega and DV01 for
  each American option in a frozen fund book, plus the book's dollar totals.
  Run summaries score them `by_tier`; leaderboard rows carry `tiers`
  (`schema/leaderboard.schema.json`).
- `tasks/practice-options-tier2/`: the tier 2 practice tasks (answers in
  `answers/practice-options-tier2/`): each takes a tier 1 book through one move
  and asks for delta and DV01 before and after, the change in value split into
  stock, vol, time and rates parts by full revaluation, and a resized delta
  hedge. A move is the book's real next quarter end, or a labelled scenario
  (`"scenario": true` in the task's market: a stock move or a parallel par-yield
  shift). Build them with
  `python -m valuation_bench.generate practice --kind options-tier2 --out tasks/practice-options-tier2 --answers answers/practice-options-tier2`;
  the moves are listed in `src/valuation_bench/data/options_tier2/moves.json`.
- `src/valuation_bench/`: the grader and the run harness.

The scored test set and its answers live in a private repository and are
refreshed every quarter, so results can't be tuned to it.

Each run's `summary.json` carries a `task_set` fingerprint when its task
directory has a `set.key` and `set.version`, so leaderboard rows scored on the
same tasks can be paired (see [docs/testing-other-models.md](docs/testing-other-models.md)).
The private test set needs its own `set.key` and `set.version`, kept in the
private repository and never published.

## Kits

The analyst track runs with one of two kits, chosen per run with
`valuation-bench run --track analyst --kit plain|ledger-models` (default `plain`):

- `plain`: Python with numpy only (`.sandbox/`).
- `ledger-models`: numpy plus the newest `fintekkers-ledger-models` release at or
  above the declared minimum (`.sandbox-ledger-models/`), with its proto comments
  and ADRs read-only at `/ledger-models-docs` inside the sandbox.

Both kits get the same task; only the sandbox and its wording differ. A
`ledger-models` run upgrades its venv from PyPI at the start, on the host, so the
host needs network for that step; the sandbox itself never has any. Each
`summary.json` and leaderboard row records `kit` and `ledger_models_version`
(`null` for `plain`); rows without `kit` ran `plain`. A run does not resume onto
another kit or package version. `prompts` and `grade` take `--kit` too.

The docs bundle in `src/valuation_bench/data/ledger_models_docs/` is copied from
a ledger-models release with
`python scripts/sync_ledger_models_docs.py --src <checkout> --tag <tag>`.

## Containers (the `claude-cli` adapter)

`claude-cli:<model>` runs only in containers, under Podman (or Docker where that is
what the machine has); see `src/valuation_bench/containers.py`:

- **Client container:** `claude -p` itself, one per task. It has network access, to
  reach the model, but not the host's loopback services. It holds the task's files
  read-only at `/task`, an empty scratch folder at `/tmp` and, on the analyst track,
  one socket to the host. Nothing else from the host.
- **Code container:** each `vbpy` call, fresh. No network, the task's files
  read-only, its scratch folder as the only writable path, no privileges, the call's
  time limit and a 4 GB memory limit. It never holds the login.
- `vbpy` takes code on standard input only (`vbpy <<'PY' ... PY`); it refuses `-c`
  and file paths.
- **Login:** each task gets the host's short-lived Claude access token, read fresh
  from `~/.claude/.credentials.json` and passed in the environment. The credentials
  file is never mounted or copied, and nothing refreshes the login inside a
  container. When the token would expire before a task could finish, the run stops
  with one message: refresh the login on the host (run any `claude` command there)
  and rerun the same command to resume from the next task.
- **Fail closed:** before the first task a run checks the engine, the pinned image
  and both containers' rules; if any is missing it exits non-zero. It never falls
  back to the host. The `anthropic` and `openai` adapters keep the host sandbox.

One-time setup on the machine that runs the bench: `scripts/build-image` builds
`container/Containerfile` and writes the image ID to `container/image.lock`. A run
accepts only that image and records its ID as `image_digest` in `summary.json`
and each reply; a run does not resume onto another image. The pin is a local image
ID, so it is **per machine**: on CI or any other machine the pinned image is absent,
`tests/container/` tests that need it fail as `blocked: <reason>`, and a
`claude-cli` run stops until `scripts/build-image` is run there and the new pin is
committed. `scripts/checks/install.sh` builds the image when the pinned one is
missing, but never rewrites the pin.

## Market data

`src/valuation_bench/data/market/` holds frozen, citable market data for the
practice books: option, stock, Treasury, rate and dividend rows, each with the
`sec.gov` or `home.treasury.gov` page it came from, or `scenario: true` and a
note for a move with no filing behind it (`market_data.schema.json`). The
practice books are Camelot Event Driven Fund on 30 Sep and 31 Dec 2025 and ZEGA
Buy and Hedge ETF on 31 Oct 2026 (a Saturday, so priced at the Friday close).
`terms.json` records each source domain's republishing terms.

The same two commands rebuild that data for any fund and date:

```sh
export VB_SEC_USER_AGENT="FinTekkers research admin@fintekkers.org"
valuation-bench marketdata fetch --cik 1281790 --series S000061828 --date 2025-09-30 \
  --selection tests/fixtures/marketdata/camelot-2025-09-30/selection.json --out <snapshot dir>
valuation-bench marketdata build --snapshot <snapshot dir> --out <extract.json>
```

- `fetch` finds the fund's `NPORT-P` for the date on EDGAR and saves every
  response it needs (the filing, Treasury par yields, issuers' dividend filings)
  into the snapshot with a `manifest.json`. N-PORT filings are saved with each
  CUSIP, ISIN and `other` identifier replaced by a stand-in (`ID-0001`, ...; the
  same identifier gets the same one within a filing, and Treasury identifiers
  and tickers are kept); their manifest entries say `"masked": "nport-identifiers"`,
  so the hash is the masked file's, not the original filing's. It sends the declared `User-Agent`
  and stays under 10 requests a second; it reaches only `sec.gov` and
  `home.treasury.gov`.
- `build` reads only the snapshot, so the same snapshot always gives the same
  bytes. The selection names the options to keep (`underlying=Akamai,expiry=2027-01`),
  `kind=treasury`, the funds a stock price may come from (`price_from`, when the
  book's fund holds no shares of an underlying) and the book's notes.
- Stock prices are value / shares of a fund's share row. FLEX options are left
  out; every other option is marked American. Dividend rows are projections
  (`scenario: true`) whose notes say how amount and ex-date were set.

Each practice book's selection and recorded responses are in
`tests/fixtures/marketdata/<book>/`; the tests rebuild the extracts from them offline.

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
