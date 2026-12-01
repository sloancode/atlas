# Longer backtest + 4 new what-ifs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 12-month backtest with tune/check split, plus what-ifs wide_stops, no_chase, clean_news, trend_filter, all_four.
**Architecture:** Extend `Variant` in backtest.py; add an `ignore` word set to news.py scoring; add period stats to each card and a `--compare DIR` mode; new manual workflow `backtest-long.yml` (download job -> matrix replay jobs -> compare job).
**Tech Stack:** Python 3.12, pandas, pytest, GitHub Actions.
**Spec:** docs/superpowers/specs/2026-12-01-longer-backtest-design.md

## Global Constraints
- Live planner rules unchanged; existing `backtest.yml` unchanged.
- Values: stop_atr_mult 1.0, max_stop_pct 8.0; no_chase skips {"ml","ms"}; SPY 20-day average of prior closes.

## Review Focus
- SPY missing from data: trend_filter must not crash (treat as no filter).
- Check period with zero trades: stats show 0 trades, no division errors.
- Exits/covers must never be blocked by any what-if.
- clean_news must not change scores of articles without price words.
- `--compare` on a folder with one report still prints a table.

### Task 1: news ignore words
**Files:** Modify `backend/app/services/trading/news.py`; Test `backend/tests/test_trading_news_ignore.py` (in test_trading_backtest.py).
**Produces:** `PRICE_WORDS: frozenset[str]`; `score_text(text, ignore=frozenset())`; `score_articles(articles, cache=None, ignore=frozenset())`.
- [ ] Test: `score_text("XYZ soars after upgrade", PRICE_WORDS) == 1`, without ignore `== 2`; "beats estimates" unchanged.
- [ ] Implement, run, commit.

### Task 2: new Variant fields
**Files:** Modify `backtest.py` (`Variant`, `VARIANTS`, `_apply_variant`, `run_backtest`, `Market.news_scores`).
**Produces:** Variant fields `cfg_changes: tuple[tuple[str, float], ...]`, `skip_kinds: frozenset[str] | None`, `clean_news: bool`, `trend_filter: bool`; `spy_trend(m, day) -> str | None` ("up"/"down"/None).
- [ ] Tests: no_chase blocks the momentum fixture (0 trades); trend_filter with SPY in a downtrend blocks the long; wide_stops trade has a smaller qty than baseline; a variant never drops a sell/cover.
- [ ] Implement, run, commit.

### Task 3: tune/check periods + compare mode
**Files:** Modify `backtest.py` (`period_stats`, `run_backtest(check_from=...)`, `comparison_markdown`, `main --check-from/--compare/--download-only`).
**Produces:** `card["periods"] = {"tune": stats, "check": stats}`, stats keys: return_pct, max_drawdown_pct, trades, win_rate_pct, profit_factor, pnl.
- [ ] Tests: period split on a 2-trade synthetic card; `main(["--compare", dir])` prints a table with tune and check columns.
- [ ] Implement, run, commit.

### Task 4: workflow backtest-long.yml
- [ ] download job (actions/cache + artifact), matrix replay job per variant, compare job writing the step summary. Commit, push, run with days=365.
