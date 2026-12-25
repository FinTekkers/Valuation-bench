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
- **Limits:** 60 seconds per call, 12 tool calls per task, 900 seconds per run. A task may set its
  own in an optional `limits` object (`sandbox_s`, `max_calls`, `timeout_s`); every adapter enforces
  `timeout_s`, the API adapters with a deadline across their tool loop.

A sandbox venv must be built from the system Python under `/usr` and live outside `/tmp`.

The `claude-cli` adapter keeps every one of these rules but runs in containers
(`src/valuation_bench/containers.py`, checked by `tests/container/`): the model client
(`claude -p`) runs in a client container holding only the task's files, with network to
reach the model, and each `vbpy` call runs in a fresh code container with no network, the
task's files read-only, its scratch folder as the only writable path, no privileges, the
call's time limit and a 4 GB memory limit. The client's only link to the host is one socket
that carries code in and text out. The login reaches the client as a short-lived access
token in its environment and never reaches the code container; code that holds the token
is refused and the token is redacted from all output. The runner image is pinned by its
ID in `container/image.lock` and recorded as `image_digest` in each run's summary. Closed-book
`claude-cli` runs use the same client container with no tools.

## The Fed P&L analyst task

`bonds.fed-pnl-analyst` (`src/valuation_bench/templates/fed_pnl_analyst.py`): the profit and loss of
the Federal Reserve's SOMA Treasury bills, notes and bonds and TIPS over a window, from raw public files
only: the NY Fed's weekly SOMA holdings and outright operation results, FiscalData auctions (SOMA's
add-ons at auction), FedInvest prices on the window ends and BLS CPI-U. FRNs and mortgage-backed
securities are left out. The model reports the market value at both ends, the total result and its four
parts (interest, maturities, sales, change in market value). The question defines each part in words,
with weighted-average cost per CUSIP and the order of the prices a holding costs.

- **Data:** frozen as published under `src/valuation_bench/data/fed_pnl/` by
  `scripts/freeze_fed_pnl.py`; tasks ship their window's cut and run offline.
- **Two calculations:** an event replay and a cash identity on the weekly holdings files with a
  closed-form average cost. Both give every part and agree within a tenth of tolerance.
- **Comparisons (tests only):** each year 2011-2025 is checked against FinTekkers' `/free/soma-pnl`
  totals (totals only: its ledger keeps FIFO lots) and against the Fed's audited statements (interest
  income, realised gains and the change in unrealised gains on Treasury securities), in `tests/fixtures/`.
- **Mistakes named:** `bill-discount-as-price`, `missed-inflation-accretion`,
  `missed-coupons-or-maturities`, `par-as-cost`.
- **Practice only:** one 2011-2025 task and four shorter windows ship in `tasks/practice-fed-pnl/`;
  their windows are listed in `data/fed_pnl/practice_windows.json`, and a scored draw never uses one.
  The template is left out of generated dev and test sets.

## American option books: two truth calculations

`src/valuation_bench/american/` values a frozen book of American options. For each position it gives
implied vol, delta, gamma, vega, DV01 and dollar delta and gamma. It also gives per-stock and book totals.
It is not a template, so no scored task comes from it.

- **Engines:** QuantLib `FdBlackScholesVanillaEngine` (Douglas, Escrowed cash dividends) and the
  bench's own numpy CRR tree, Black-Scholes last step, Richardson `2 P(2N) - P(N)`. The CRR side
  imports nothing from QuantLib. Each engine solves implied vol with its own pricer and root finder.
- **Shared inputs (`inputs.py`):** Treasury par yields bootstrap to continuously compounded zero rates.
  Interpolation is linear in zero rate, flat at both ends, with a `t=0` node. Each par yield reprices
  within 1e-8. The day count is Actual/365 Fixed for expiry, ex-dates and pillars. A dividend is in an
  option's life when valuation date < ex-date <= expiry. An expiry past the last pillar is rejected.
- **Units, defined once in `inputs.py`:** vega in USD per position per vol point. DV01 in USD per
  position for a +0.01% parallel shift of every zero rate, implied vol held, which is RHO / 100 x
  multiplier x contracts. Dollar delta is delta x spot x multiplier x signed contracts, plus shares x spot.
- **Gate:** `book.build_book` first checks both engines against QuantLib's `juValues` anchor table
  (`anchors.SOURCE`). It then values the book with each engine. The book file is written only when
  every position, stock and book field agrees within a tenth of task tolerance. Otherwise it raises
  `AnchorFailure` or `Disagreement`.

## Scoring

- Each output passes or fails within its tolerance; tasks get partial credit.
- **Convention diagnosis:** a wrong answer is recomputed under common
  alternative conventions (wrong day count, T+0 vs T+1, simple vs compounded,
  a missed holiday). The report says why the model missed, not only that it
  did.

## Sets

- Public dev set (~100 tasks, with answers): this repository.
- Public practice set: the Fed P&L analyst windows, answers kept beside the tasks.
- Private test set (~400 tasks): `FinTekkers/valuation-bench-private`.
  Answers never leave it. Refreshed quarterly.

## Leaderboard

`fintekkers.org/free/benchmark`: score per model, track, area and level,
convention-error breakdown, and cost per run.
