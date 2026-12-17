# Trading skills (third-party, reviewed copy)

These 8 folders are copied from [agiprolabs/claude-trading-skills](https://github.com/agiprolabs/claude-trading-skills)
at commit `981e1d736cdc02bdc1c55c74ec9224e956414706` (MIT license, see `THIRD_PARTY_LICENSE.md`).
Claude Code picks them up automatically when working in this repo.

They are plain instructions plus small example Python scripts. They were read before being added:
no install scripts, no hooks, no MCP server, and nothing reads Alpaca keys, `backend/.env` or other secrets.
The only network calls are in optional crypto examples (`regime-detection`, `volatility-modeling`) that fetch
prices from Birdeye, and only if a `BIRDEYE_API_KEY` is set. The bot itself does not use any of this code.

Chosen because they match the bot's open problems:

| Skill | Helps with |
|---|---|
| walk-forward-validation | Tune/check splits, catching overfitting in backtests |
| regime-detection | Market-trend filter (don't short into a rising market) |
| exit-strategies | Stops that sit outside normal noise, trailing stops |
| volatility-modeling | Better ATR/volatility estimates for stops and sizing |
| position-sizing | Volatility-adjusted sizing |
| risk-management | Drawdown limits and circuit breakers |
| portfolio-analytics | Sharpe, drawdown, profit factor for the scorecard |
| strategy-framework | Writing each strategy down with clear entry/exit rules |

To update: re-review the upstream diff, then copy the folders again and change the commit above.
Do not switch to the `npx @agiprolabs/claude-trading-skills` snippet: that npm package does not exist,
so anyone could publish code under that name later.

---

# Second pack: tradermonty/claude-trading-skills (US stocks)

These 11 folders are copied from [tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills)
at commit `7dbb808417af25a379027cb43231418effe8f4cd` (MIT license, see `THIRD_PARTY_LICENSE_tradermonty.txt`).

Reviewed before adding: no hooks, no MCP server, no install scripts, no shell commands, nothing posts data anywhere,
and none of the 11 reads Alpaca keys or `backend/.env`. Network use is read-only downloads:
- Financial Modeling Prep (needs `FMP_API_KEY`, only if you run the scripts): market-top-detector, ftd-detector,
  earnings-trade-analyzer, pead-screener, stockbee-episodic-pivot-analyzer, signal-postmortem
- Public CSVs published by the pack's author (no key): market-breadth-analyzer, uptrend-analyzer, market-top-detector
- backtest-expert, strategy-pivot-designer, exposure-coach: no network at all

Left out on purpose: parabolic-short-trade-planner and portfolio-manager (their scripts read Alpaca keys; not needed),
crypto, options, futures, dividend and long-term investing skills, and the author's own tooling.

| Skill | Helps with |
|---|---|
| backtest-expert | Stress-testing backtests honestly (costs, out-of-sample, robustness) |
| strategy-pivot-designer | Spotting when tuning has stalled or is overfitting, and proposing a different approach |
| signal-postmortem | Reviewing which signals failed and why (false positives, wrong market regime) |
| market-breadth-analyzer | 0-100 score for how many stocks are rising (market health) |
| uptrend-analyzer | 0-100 market-environment score from uptrend ratios |
| market-top-detector | Warning signs of a market top (distribution days, leaders breaking down) |
| ftd-detector | Confirming a market bottom (follow-through day), so longs restart at the right time |
| exposure-coach | Combines the above into "new entries allowed or stay in cash" and how much to have invested |
| earnings-trade-analyzer | Scoring stocks after earnings (gap size, trend, volume) |
| pead-screener | Post-earnings drift: stocks that keep rising after a good report |
| stockbee-episodic-pivot-analyzer | Big news-driven gap-ups (earnings, FDA, deals) worth trading on day 1 |

---

# last30days (social buzz research)

`last30days/` is copied from [mvanhorn/last30days-skill](https://github.com/mvanhorn/last30days-skill)
at commit `28fc8d4f40f8a9b53278e562075b78fe333ee417` (v4.8.1, MIT, see `THIRD_PARTY_LICENSE_last30days.txt`).
Left out: the demo images/audio in `assets/`, the plugin's Stop hook, and the maintainer-only scripts that upstream's own build excludes (build-skill.sh, compare.sh, verify_v3.py, test-*).

What it does: searches what people said about a topic in the last 30 days (Reddit, StockTwits bullish/bearish ratio,
Polymarket odds, Hacker News, GitHub, and more) and writes a short brief. Useful for checking the "buzz" around a ticker
before or after a trade. It is a research tool for Claude; the bot does not call it.

Reviewed before adding (read, not run):
- Python standard library only, no install step, no telemetry.
- Reads only its own config (`~/.config/last30days/.env` or `.claude/last30days.env`), never `backend/.env`;
  nothing mentions Alpaca.
- It can read browser cookies (Reddit/X logins) and the macOS keychain, but only after asking and getting a yes.
  In cloud sessions there is no browser, so this never happens.
- Free with no key: Reddit, StockTwits, Polymarket, Hacker News, GitHub. X, YouTube, TikTok and others need
  paid API keys; none are configured, so those sources are simply skipped.

---

# trader-skill (jakeschincariol): 2 of 11

`trader-analyst/` and `trader-pelosi/` are copied from [jakeschincariol/trader-skill](https://github.com/jakeschincariol/trader-skill)
at commit `5189e79b9a480755a3733ac9713f5353981dbe18` (MIT, see `THIRD_PARTY_LICENSE_trader-skill.txt`).

| Skill | Helps with |
|---|---|
| trader-analyst | A company's reported numbers straight from SEC filings (revenue, margins, EPS vs a year ago). No key, unlike the FMP-based earnings skills |
| trader-pelosi | Stock trades disclosed by members of Congress (House filings), as soon as they post |

Reviewed before adding (read, not run): plain Python standard library, no install, no hooks, no keys read.
Network: SEC EDGAR and the House Clerk's disclosure site only (read-only). trader-pelosi uses `pdftotext` if
installed. Both write their files to a `trader/` folder, which is git-ignored. They need a SEC User-Agent
(`SEC_USER_AGENT="name email"`).

Left out: trader-broker (places orders through an Alpaca connector; the bot already trades on its own) and
trader-risk, trader-news, trader-budget, trader-rebalance, trader-tax, trader-copycat, trader-screener,
trader-alerts (long-term manual investing tools, or things the bot already does in code).

---

# Validation and cost-realism skills (Dec 17, 2026)

Added to fill gaps found in the Dec 17 audit: Atlas had no multiple-testing correction, no
market-vs-edge split, and no check of modeled costs against real fills. All 8 were read before
being added (not run). None has hooks, an MCP server, an install step, API keys or network calls.

From [tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) at commit
`405c5a8` (MIT, same license text as `THIRD_PARTY_LICENSE_tradermonty.txt`). Python standard library only, offline:

| Skill | Helps with |
|---|---|
| trading-strategy-auditor | Independent audit of a finished backtest: recomputes metrics, deflated Sharpe, paired bootstrap vs a baseline, exposure-matched control. Always ends "research only; not approval to trade" |
| residual-edge-analyzer | Splits a strategy's returns into market/sector exposure and leftover edge (OLS with HAC t-stats, rolling stability, by regime) |

From [Kryhr/26-quant-trading-skills](https://github.com/Kryhr/26-quant-trading-skills) at commit
`80c2f86` (MIT, see `THIRD_PARTY_LICENSE_kryhr.txt`). Markdown method guides only, no code:

| Skill | Helps with |
|---|---|
| statistical-significance-and-deflated-metrics | Correcting a Sharpe for how many variants were tried (deflated Sharpe, PBO) |
| lookahead-bias-detection-methodology | Mechanical tests that catch lookahead bias in a backtest |
| transaction-cost-and-market-impact-modeling | Costs tied to spread, volatility and order size; 1.5x/2x/3x cost stress |
| backtest-vs-broker-fill-reconciliation | Comparing simulated fills with the paper account's real fills |
| live-vs-backtest-drift-monitoring | Deciding when live results have drifted outside the backtest's expected range |
| monte-carlo-trade-resampling-and-drawdown-distribution | Bootstrap drawdown and return bands instead of one backtest path |

The Kryhr guides link to sibling skills that were not copied (for example overfitting-and-robustness-checks);
those links simply don't resolve. `backtest-expert` and `walk-forward-validation` above cover the same ground.

Left out on purpose: brainbytes-dev/everything-claude-trading (hooks run Node scripts on every edit; MCP config
starts unpinned `npx` servers, some needing paid keys), HyperFrequency/skills (no license; live crypto trading),
and tradermonty skills that need an FMP key or duplicate what Atlas already has.
