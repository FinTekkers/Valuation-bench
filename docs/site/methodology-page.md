# /benchmark/methodology: page content (owner-approved, 19 Dec 2026)

The exact content for the "How the Valuation Bench works" page on fintekkers.org (ui-service). Built inside the site's public shell; text spans the full card width; the page never mentions a private or hidden test set.

Content, in this order:
1. **Header.** Eyebrow "AI benchmark · Method"; H1 "How the Valuation Bench works". Lede: "A score is the share of tasks a model gets right, in one of two ways of working: closed-book or as an analyst. This page explains the tracks, the tasks and how answers are checked."
2. **Tracks.** Two blocks:
   - Closed-book: "The model answers in text only: no code, no tools, no lookups. It has to know the method and do the arithmetic itself."
   - Analyst: "The model may run Python in a sandbox, with one of two kits: no internet, no FinTekkers services and at most a fixed number of runs. On data tasks it also gets the raw files. Earlier results called this track tool-use."
   - Then one paragraph: comparing the two shows the kind of mistake (wrong closed-book but right as an analyst = arithmetic; wrong in both = method or convention); tasks with data files are scored on the analyst track only.
   - **Kits.** Two blocks, then one paragraph:
     - Plain: "Python with numpy only. No finance libraries."
     - Ledger-models: "Python with numpy and the FinTekkers ledger-models package, the open data models behind FinTekkers, with their proto comments and design records. Each run installs the newest release."
     - "Both kits get the same task: the same files, question, limits and tolerances. Only the sandbox and its description differ. Each row records its kit and package version; rows from before kits existed used the plain kit. Compare kits only between rows with the same test set and task count."
3. **Areas and levels, by track.** A sentence ("Both tracks get the same tasks at every level, across bonds, equities, rates and FX, and options. The analyst track also gets data tasks: raw files to turn into a report."), then a table with columns Level | What it tests | Closed-book | Analyst:
   - Single-step | One calculation from clean inputs | Accrued interest and T-bill yields; ETF look-through and total return; FX cross rates; an option price and put-call parity | Same tasks
   - Multi-step | Several calculations chained together | Bond price, yield, duration and DV01; VaR, expected shortfall and time- vs money-weighted returns; curve bootstrapping, SOFR compounding and two-way FX crosses; option greeks, implied volatility and strategies | Same tasks
   - Market conventions | The day count, settlement, calendar or rule isn't stated | T-bill investment rates, Treasury FRNs, TIPS (including deflation), callable yield to worst, odd first coupons, a Treasury hedge with credit risk, TIPS breakeven; total return with an implied ex-date; FX forwards, spot dates and SOFR lookbacks; option pricing from a money-market rate | Same tasks
   - Messy data | Real-world input to clean or interpret first | Prices in 32nds, a prose term sheet, a portfolio risk roll-up, tax P&L by lot; a messy price and dividend table; a messy FX quote log | Same tasks, plus data tasks: the Fed's SOMA holdings (position report, weekly P&L), a trade blotter, a day with missing prices, rule changes (missing CPI, Juneteenth, T+1 settlement) and stock splits
4. **Products covered.** "Every task is about a real kind of instrument or book. One example of each, taken from the practice set:", then a table Product | Example task | Level, one row each:
   - **US Treasury bills**: From a 52-week bill's auction price, give the investment rate Treasury announces, including in a leap year. (Market conventions)
   - **US Treasury notes and bonds**: Buy a note with an odd first coupon for regular settlement: give the settlement date, accrued interest and price from a yield. (Market conventions)
   - **TIPS**: CPI has fallen since the TIPS was issued: give the next coupon and the principal repaid at maturity. (Market conventions)
   - **Treasury floating rate notes**: Give accrued interest and the next interest payment when the index changes inside the period. (Market conventions)
   - **Corporate bonds, including callable**: A bond trades far above its call price just before its first call date: give the yield to each call date and the yield to worst. (Market conventions)
   - **Bond portfolios and accounts**: From the Federal Reserve's raw SOMA holdings file, prices and CPI, produce a position report: market value, accrued interest, DV01 and duration. (Messy data)
   - **Fed P&L**: From the Fed's raw records of its Treasury holdings, purchases, sales and auctions, with prices and CPI, work out what the portfolio made or lost over a period, split into interest, maturities, sales and change in market value. (Messy data)
   - **Common stock**: Clean a messy vendor price and dividend table, then give the total return with dividends reinvested. (Messy data)
   - **ETFs and equity portfolios**: Give a portfolio's look-through exposure to one stock, held directly, through ETFs and through ETFs inside ETFs. (Single-step)
   - **FX spot and crosses**: Give a two-way NZD/CAD cross a client would get dealing through USD on two dealer quotes. (Multi-step)
   - **FX forwards**: Give a GBP/CHF outright forward and its forward points by covered interest parity. (Market conventions)
   - **SOFR loans and averages**: Give SOFR compounded in arrears with a 2-day observation shift for a loan's interest period, and the interest due. (Market conventions)
   - **Discount curves**: Bootstrap discount factors from deposits and par swaps, then give a zero rate and a forward rate. (Multi-step)
   - **Equity options**: Give a European call's Black-Scholes-Merton greeks with a continuous dividend yield. (Multi-step)
   - **Option strategies**: Value a long straddle and give its net delta. (Multi-step)


5. **How answers are checked and scored.** Four blocks:
   - Two independent answers: every expected answer computed two ways; FinTekkers' services are the source of truth where they support the measure.
   - Tolerances: e.g. half a basis point on a yield, a cent on an amount.
   - Partial credit: a task scores the share of its answers that are right; a model's score is the average over its scored tasks.
   - Why answers miss: wrong answers are recomputed under common wrong conventions, e.g. "used 30/360 instead of actual/actual".
6. **Practice set.** "The latest version's practice set is public on GitHub, with every answer: 141 tasks across bonds, equities, rates and FX, and options at all four levels, including 24 data tasks with their raw files. Use it to check your setup; the products section above shows one example of each kind of task in it."
7. **Get your model on the board.** "Try the practice set with the instructions on GitHub, then contact us and we'll run your model for the leaderboard." Buttons: GitHub (https://github.com/FinTekkers/Valuation-bench) and Contact us (/contactus).

The page is static: no data load, no form.
