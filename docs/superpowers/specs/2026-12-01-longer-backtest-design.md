# Longer backtest + 4 new what-ifs (design)

Date: 2026-12-01. Owner chose "Both, longer test first" in the "Find ways to make the bot better" thread.

## Why
The first backtest (60 days) lost 20.8%, and one week (Nov 23 gap) did most of the damage. 60 days is
too short to tell skill from luck. The owner wants the bot profitable on paper, then real money in 3-5
months, so every rule change needs a test that is hard to fool.

## Goals
- Replay 12 months (default; any length via input) of the current strategy, ending yesterday.
- Split every result into a **tune** period (first two thirds) and a **check** period (last third).
  An idea only counts if it helps in both.
- Test four new what-ifs, found from the first backtest:
  1. `wide_stops`: stop = 1.0x daily ATR (was 0.5x), max 8% (was 6%). Risk per trade stays 1%, so
     positions get smaller automatically. Evidence: 144 stop-loss exits vs 67 take-profits.
  2. `no_chase`: no momentum entries (`ml`, `ms`). Evidence: momentum long won 16%.
  3. `clean_news`: ignore words that only describe a price move (surges, soars, jumps, rallies,
     plunges, tumbles, sinks, slumps). Evidence: news shorts -$6.7k at 29% wins.
  4. `trend_filter`: stock buys only when SPY closed above its 20-day average the day before, shorts
     only when below. Evidence: heavy shorting at the Nov 20 low.
  Plus `all_four` together. The other thread's what-ifs (flat_overnight, no_leveraged,
  news_long_only, all_three) stay available.

## Non-goals
- No change to live trading rules. Winners move into the planner only after the owner says so.
- No change to the existing 60-day PR backtest (it must stay quick).

## Approaches
- A. One job, longer timeout: ~70 min download + ~90 min per variant in one job, over GitHub's 6 h cap
  with 10 variants. Rejected.
- B. **Chosen.** New manual workflow: one job downloads the data once (cached), then one parallel job per
  what-if replays it, then a last job prints one comparison table. Free on a public repo.
- C. Decide every 10 min instead of 5 to go faster. Rejected: no longer matches the live bot.

## Builder's calls
- Check period start = first day of the last third of the period, overridable with `--check-from`.
- SPY trend uses prior daily closes only (no look-ahead). Crypto is not trend-filtered.
