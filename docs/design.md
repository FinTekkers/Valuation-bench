# Valuation Bench: design (v1)

Owner decisions (15 Dec 2026): both tracks, public leaderboard, v1 covers
bonds, equities and ETFs, rates and FX, and options.

## Tasks

One JSON file per task (`schema/task.schema.json`):

- `instrument`: the terms (e.g. coupon, dates, day count, call schedule).
- `market`: the data the model may use (prices, curve, fixings, closes,
  holiday calendars).
- `question`: plain English.
- `outputs`: each required answer with a name, unit and tolerance, e.g.
  yield to worst in % within 0.5 bp, DV01 in $ per 1mm face within 0.5%.

Tasks are generated from templates with randomised terms, so instances can't
be memorised.

## Areas and ground truth

| Area | Example tasks | Ground truth |
|---|---|---|
| Bonds | accrued, price/yield, duration, DV01, TIPS index ratio, FRN coupon with lockout, callable yield to worst, T-bill yields | FinTekkers valuation-service, cross-checked with QuantLib |
| Equities and ETFs | total return with dividends, split/dividend adjustment, VaR/ES, ETF look-through | an independent reference implementation, computed two ways |
| Rates and FX | SOFR compounding (lookback/shift), bootstrap, FX forward points, cross rates, value dates on holiday calendars | the same, plus published NY Fed / Treasury figures where they exist |
| Options | Black-Scholes price and greeks, implied vol, put-call parity | QuantLib, anchored to textbook values |

A task ships only when two independent computations agree on every answer.

## Levels

1. Single-step (e.g. accrued interest).
2. Multi-step (e.g. yield from price, then duration).
3. Convention-heavy (day counts, settlement, holidays, ex-coupon, lockouts).
4. Raw data (work from messy files, e.g. vendor quotes in 32nds).

## Tracks

- **Closed-book:** the model answers in text.
- **Analyst** (called tool-use in v0.1): a sandbox with Python and numpy, plus any raw data files the task provides, no finance libraries and no
  internet. The gap between the tracks is a headline result.

The analyst sandbox (`src/valuation_bench/sandbox.py`) enforces these rules on every tool call, and
`tests/sandbox/` checks each one per sandbox venv (`pytest --venv PATH` or `VB_SANDBOX_VENVS`):

- **Files:** task code sees only its own task folder (read-only, as its working directory), the
  chosen venv and the system Python. Nothing else on the host exists inside the sandbox.
- **Scratch:** `/tmp` is the only writable place. It is the task's own, lasts across that task's
  calls and is removed after its last one.
- **Network:** none. `lo` is the only interface, so connections and DNS lookups fail.
- **Processes:** a PID namespace with its own `/proc`; host processes are not visible.
- **Privileges:** `no_new_privs` is set, all capabilities are dropped and `sudo` fails.
- **Fail closed:** if any rule cannot be put in place the code does not run, and the call is an
  infrastructure error, never a graded reply.
- **Limits:** 60 seconds per call, 12 tool calls per task, 900 seconds per CLI run.

A sandbox venv must be built from the system Python under `/usr` and live outside `/tmp`.

## Scoring

- Each output passes or fails within its tolerance; tasks get partial credit.
- **Convention diagnosis:** a wrong answer is recomputed under common
  alternative conventions (wrong day count, T+0 vs T+1, simple vs compounded,
  a missed holiday). The report says why the model missed, not only that it
  did.

## Sets

- Public dev set (~100 tasks, with answers): this repository.
- Private test set (~400 tasks): `FinTekkers/valuation-bench-private`.
  Answers never leave it. Refreshed quarterly.

## Leaderboard

`fintekkers.org/free/benchmark`: score per model, track, area and level,
convention-error breakdown, and cost per run.
