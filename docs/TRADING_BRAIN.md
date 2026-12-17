# Trading Brain (research memory)

The Trading Brain is the research and record-keeping side of Atlas. It collects research,
remembers it, tests strategy ideas and keeps an honest record of every prediction and trade
idea. **It never places orders and never changes the bot's trading rules** (`config.LIVE`).
Any change to how the bot trades still needs the owner's approval.

Code lives here, in `backend/app/brain/` (public repo, code only). Data never goes in this repo:

| What | Where |
|---|---|
| Structured records (SQLite) | `brain.db` in the server's state folder (`ATLAS_BRAIN_DB` to change) |
| Backups | `brain-backups/` next to the database (gzipped, newest 7 kept) |
| Readable notes | `Trading-Brain/` in the private vault repo (`ATLAS_VAULT_DIR`) |

## Build status

| Phase | Status |
|---|---|
| 1. Audit and plan | done (Dec 6, 2026) |
| 2. Foundation: config, modes, database, memory records, activity log, backups | done |
| 3. Obsidian notes: folder tree, system notes, safe note writer, record notes | done |
| 4. Search (keyword, filters, similar setups, combined ranking) | done |
| 5. Research pipeline (Alpaca prices and news, RSS, FRED, SEC filings, facts, Form 4) | done |
| 7. Swing backtester and validation | done |
| 6. Research agents and independent risk layer | done |
| 8. Opportunity scanner, trade journal, prediction tracking, simulated paper ledger | done |
| 9. Daily, weekly, monthly reports, dashboard, daily timer | done |
| 10. Replay evaluation | done |
| 11. Paper-trading readiness gates | done (real paper orders not built: owner decision) |
| 2-B. Performance truth engine (forecasts from research, scan and the live bot, scored at 1/5/20/60 days) | done |
| 2-H core. Research-side Claude layer (caps, cache, cost log) | done |
| 2-C. Independent adversarial reviewer + research rebuttal | done |
| 2-D. Strategy promotion stages 1-6 with history | done |
| 2-E. Hybrid memory: local meaning model, explained relevance, pre-research context | done |
| 2-F. Research quality: claim types, verification, conflicts, freshness | done |

## Operating modes (`ATLAS_BRAIN_MODE`)

- `research` (default): research and reports only. No trades of any kind.
- `paper`: also tracks **simulated** trades in the database. Still never sends orders.
- `live`: designed for later and refused on purpose. Setting it stops every brain command.

## History rules

- Research, predictions, proposals, trade events, risk checks, strategy versions, backtests,
  the activity log and API usage are **append-only**. SQLite triggers refuse any UPDATE or DELETE.
- A correction is a new version (`memory.correct`) that points at the one it replaces and says
  why. The original stays exactly as written.
- Stale or disputed research gets a flag row (`outdated`, `disputed`, `duplicate`; `cleared`
  cancels earlier flags). Nothing is deleted.
- The same story from several outlets is stored once (`story_key`); extra outlets are kept as
  coverage and are **not** counted as extra evidence (`memory.independent_evidence`).
- Every record keeps its source link, publication time, retrieval time and evidence level
  (`verified`, `reported`, `derived`, `hypothesis`). Times without a time zone are refused.
- A lookup that finds nothing returns nothing. The system never fills a gap with a made-up record.
- Text from news, filings and web pages is stored as data only. It is never run or followed as
  instructions.

## Database tables (schema v13)

| Table | Holds |
|---|---|
| `sources` | where information comes from, with a 0-1 reliability score |
| `records` | versioned memory records (news, filings, research, regime, lessons, notes) |
| `record_sources` | extra outlets for the same story |
| `record_links` | related / supports / contradicts links between records |
| `record_flags` | outdated, disputed, duplicate, cleared |
| `current_records` (view) | latest version of each record, with first-created and last-updated times |
| `records_fts` | keyword search index (BM25) |
| `predictions`, `prediction_outcomes` | measurable forecasts with a fixed horizon, and their scores |
| `forecasts`, `forecast_outcomes` | truth engine: one row per idea and horizon (1/5/20/60 days), and its score |
| `forecast_excursions` | per scored forecast: MFE/MAE and its move vs SPY and its sector ETF |
| `fill_costs` | per paper-account fill: reference price (quote mid, stop or limit) and slippage in bps |
| `llm_calls` | every research-side Claude attempt: agent, task, model, prompt version, tokens, cost, status |
| `adversarial_reviews` | each challenge of a proposed trade, the rebuttal, and the verdict before and after |
| `strategy_stages` | strategy promotion history: one row per stage per assessment, plus owner approvals |
| `record_embeddings` | meaning vectors for records (derived index, rebuildable; not history) |
| `record_quality` | news labels: claim type, key claim, event date, verifiable, confirming filing, outlets, freshness |
| `portfolio_risk` | portfolio stress tests per run (research ledger and live paper account): exposure, shocks, events, volatility, breaches |
| `proposals`, `trade_events`, `risk_checks` | trade theses (also rejected ones), simulated trade life, risk verdicts |
| `strategy_versions`, `backtests` | every strategy version and every test run with its full config |
| `activity_log`, `api_usage` | what each part did, and how many calls each provider got |
| `cache` | short-lived downloads; the only table whose rows may be replaced |

## Commands

Run from `backend/` (on the server: `cd ~/atlas/backend`):

```
.venv/bin/python -m app.brain status   # mode, file locations, row counts, API calls (30 days)
.venv/bin/python -m app.brain check    # integrity, broken links, missing append-only guards
.venv/bin/python -m app.brain backup   # gzipped copy into brain-backups/
.venv/bin/python -m app.brain notes    # create Trading-Brain/ folders in the vault (safe to repeat)
.venv/bin/python -m app.brain search "export ban" --ticker NVDA --days 365
.venv/bin/python -m app.brain ingest   # today's research download (--steps prices,news)
.venv/bin/python -m app.brain backtest # test all swing strategies (--strategy breakout)
.venv/bin/python -m app.brain research NVDA  # every research agent on one stock (--strategy breakout)
.venv/bin/python -m app.brain scan     # entry-rule matches today; researches the top 5 (--limit 5)
.venv/bin/python -m app.brain journal  # score due predictions, run the simulated ledger, accuracy
.venv/bin/python -m app.brain daily    # everything above in order, plus reports and a backup
.venv/bin/python -m app.brain replay   # re-run research on past days, check the next 20 days
.venv/bin/python -m app.brain readiness  # the gates before real paper orders are proposed
.venv/bin/python -m app.brain truth    # score due forecasts, write the Intelligence dashboard
.venv/bin/python -m app.brain claude   # research Claude spend and calls (--check: one tiny paid call)
.venv/bin/python -m app.brain costs        # real paper-fill slippage vs the 10 bps the backtests assume
.venv/bin/python -m app.brain attribution  # market vs sector vs real edge, strategies and predictions
.venv/bin/python -m app.brain promote  # walk every strategy through the promotion stages (after backtest)
.venv/bin/python -m app.brain promote momentum --approve --by NAME  # owner approval, stage 6
.venv/bin/python -m app.brain memory index  # embed new memory records (local model)
.venv/bin/python -m app.brain memory NVDA   # what memory retrieves before researching NVDA, and why
.venv/bin/python -m app.brain quality NVDA  # label NVDA's recent news; without a ticker: the 30-day report
.venv/bin/python -m app.brain portfolio     # stress tests: research ledger + live paper account (read only)
.venv/bin/python -m app.brain dashboards    # rewrite the Master, Strategy and System dashboards
```

On the server the same commands run with the settings loaded through the helper:
`atlas-bot brain status`, `atlas-bot brain ingest`, `atlas-bot brain search "words" --ticker NVDA`,
`atlas-bot brain backtest`, `atlas-bot brain research NVDA`, `atlas-bot brain scan`,
`atlas-bot brain journal`.

## Notes in Obsidian (phase 3)

- `notes.init_vault` creates the `00-System` ... `10-System-Logs` tree with an index note per
  top folder. It is safe to run again: it never touches an existing note.
- `00-System`: SYSTEM-OVERVIEW, AGENT-INSTRUCTIONS, TRADING-PHILOSOPHY, MEMORY-RULES and
  CHANGELOG are written once and are the owner's to edit. RISK-MANAGEMENT and DATA-SOURCES are
  rebuilt from the code each run, so they always match `config.LIVE`.
- Bot notes carry `generated: true`. The bot only rewrites its own generated notes, never a note
  a person wrote, and never a record or thesis note (those are written once).
- Record notes show properties (id, ticker, evidence, source, published, retrieved, flags),
  a "historical record" line, corrections as separate `v2`, `v3` notes, and outside text as an
  escaped quote, so nothing from the web can run as Obsidian code or links.

## Search (phase 4)

`app/brain/retrieval.py`:

- `keyword()`: full-text search with BM25 ranking. Every word is quoted, so search text can't
  inject search operators.
- `recent()`: filters only: ticker, category, sector, event type, strategy, regime, source,
  evidence, market, date range. Latest versions only unless `all_versions=True`.
- `similar()`: "similar setups / similar market conditions" by comparing numeric features
  stored in a record's `meta["features"]` (e.g. RSI, ATR %, gap, relative volume), each scaled
  by its spread. Records sharing fewer than 2 features are skipped.
- `semantic()` (phase 2-E): meaning-based matches from a small local model
  (`app/brain/embeddings.py`: BAAI/bge-small-en-v1.5 via fastembed, CPU, no key, ~70 MB
  downloaded once into `brain-models/` in the state folder). Each record's title and start of
  its body is stored as a vector in `record_embeddings` (a rebuildable index keyed by model).
  Cosine at or below 0.55 counts as unrelated.
- `search()`: hybrid. Relevance = 0.6 meaning + 0.4 keywords for text (keywords only without
  the model), plus numeric closeness for features. Score = 0.6 relevance + 0.15 context (same
  stock, sector, market regime, strategy as the situation) + 0.15 source reliability + 0.1
  recency (30-day half-life), halved for outdated or disputed records. Matches below 0.12
  relevance are dropped, the same story from several outlets counts once, and without a
  ticker filter no stock gets more than 3 places. Every hit lists **why** it was picked
  ("close in meaning (0.82)", "same sector (Semiconductors)", "historical (40 days old)", ...)
  and whether it is current or historical.
- `context_for()`: what the history agent reads before a stock is analysed, in sections:
  earlier records on the company, the same sector's news, comparable earnings events in the
  sector, similar setups, the stock's past 20-day forecasts from the truth engine (how many
  were right), and past mistakes in similar situations (wrong-direction losing forecasts in
  the same sector or strategy, same regime first). Never anything recorded after the research
  day. Warnings: fewer than 5 independent observations, how many results are historical,
  flags, and when meaning-based search is off. An empty memory returns `found: 0` and "Do not
  assume any". The findings (top 3 retrieved notes with reasons, past forecasts, past
  mistakes) go into the research report, so the adversarial reviewer sees them too.
- `memory index` embeds new records (the daily run does it after ingest); `memory TICKER`
  prints the sections with reasons. `ATLAS_BRAIN_EMBEDDINGS=off` turns the model off; if the
  model can't load, search runs without it and says so.

## Research pipeline (phase 5)

`python -m app.brain ingest` runs these steps. Each runs on its own: a failing source is
written to the activity log and the report, and the other steps still run.

| Step | Source | Stored as |
|---|---|---|
| universe | the current S&P 500 member list (public CSV, github.com/datasets/s-and-p-500-companies), downloaded at most once a week; a broken or partial download is ignored and the saved copy kept | `universe_sp500.json` in the state dir |
| prices | Alpaca daily bars (split and dividend adjusted, IEX feed), about 10 years on the first run (and once more if the stored history is shorter), then incremental, 50 symbols per call | `daily_bars`, plus a freshness check against Alpaca's market calendar |
| news | Alpaca news since the last run (at most 3 days back); articles naming more than 3 stocks are skipped | memory records, evidence `reported`, event type guessed from keywords |
| rss | Yahoo and Google headlines for the core list's stocks (not all 500, which would take half an hour), 1 request a second | memory records; a headline already stored from another outlet becomes extra coverage |
| macro | FRED public CSVs: 10y and 2y yields, curve, fed funds, CPI, unemployment, payrolls, dollar, high-yield spread, VIX, oil. If FRED doesn't deliver (it times out from some cloud servers), yields and the curve come from the US Treasury's daily yield-curve CSV and VIX from Cboe's VIX history CSV, the publishers FRED copies them from | `macro_series` |
| filings | SEC 8-K / 10-Q / 10-K of the last 30 days (8-K item 2.02 = earnings release) and Form 4 insider trades | memory records (evidence `verified`), `insider_trades` |
| earnings_history | one time, only with `--steps earnings_history`: past earnings releases (8-K item 2.02) for the last 10 years from each company's full SEC filing list, so the PEAD strategy can be backtested | memory records (evidence `verified`) |
| facts | SEC XBRL company facts (revenue, profits, EPS, cash flow, capex, cash, debt, equity, shares), each company at most once a week; the big download itself isn't cached (downloads over 2 MB never are, which keeps brain.db and its backups small) | `fundamentals`, with each value's filing date |

- **Point in time:** `market_data.bars(until=day)` never returns later days;
  `sec.known_on(ticker, concept, day)` and `sec.quarters(...)` only return numbers filed by
  that day (a later restatement is ignored); `sec.quarters` derives a quarter from
  year-to-date figures when a filing only states those (cash flow in a 10-Q, the 10-K year); `sec.insider_summary(ticker, day)` only counts filings made by then.
- **Universe:** `app/brain/universe.py`: a core list of about 125 liquid ETFs and large stocks
  with sectors, plus the current S&P 500 members (about 620 symbols in all), with GICS sectors.
  `ATLAS_BRAIN_UNIVERSE=core` keeps the core list only (use it on a server with little memory:
  a full backtest over 620 symbols needs about 800 MB). Add more with
  `ATLAS_BRAIN_UNIVERSE_EXTRA=ABC,XYZ`. Both lists are today's names, so backtests on them have
  survivorship bias; they say so. To cut most of it, backtests (and replays) never buy or rank
  a stock before the day it joined the S&P 500 (from the list's "Date added"); companies later
  dropped from the index are still missing. The long SEC steps print progress every 50 companies. After the
  first run with the S&P 500, run `ingest --steps earnings_history` once more so the new
  companies get their past earnings dates too.
- **SEC contact line:** the SEC steps need `ATLAS_BRAIN_SEC_USER_AGENT="Your Name you@email"`
  (add it with `atlas-bot settings`). It is separate from the bot's `SEC_USER_AGENT`, so setting
  it can't change trading. Without it those steps report "unavailable".
- **Downloads** (`fetch.py`): cached in the `cache` table, paced per provider, 429/5xx retried,
  responses over 30 MB refused, every call counted in `api_usage`. Remote RSS and Form 4 XML is
  read with small regexes, never an XML parser; RSS links that aren't `https://` are dropped.

## Research agents and risk layer (phase 6)

`app/brain/agents.py`, `risk.py`, `research.py`. There is no AI model behind the agents (no
`ANTHROPIC_API_KEY`): each one is a set of written rules over stored data, and its report lists
its facts (with numbers and dates), its interpretation, its warnings, and the data it used.

| Agent | Reads | Says |
|---|---|---|
| regime | SPY/QQQ (the bot's own `regime.py`), universe breadth, sector ETFs, XLY/XLP and HYG/IEF, FRED/Treasury/Cboe macro | strong uptrend / weak uptrend / sideways / downtrend, volatility, risk-on or off |
| technical | the stock's prices | trend, averages, RSI, ATR, volume ratio, strength vs SPY, support/resistance, an invalidation level |
| stock | SEC numbers filed by the day | revenue growth, net margin, free cash flow, debt/equity, rough P/E; a thesis and an opposing thesis |
| catalyst | stored news and filings, last 10 days | distinct stories (the same story from three outlets counts once), verified filings, price move since |
| history | similar past setups across the universe, plus memory | how many, forward 20-day returns vs all days, a t-statistic |
| risk | `risk.py` | can reject; nothing overrides a rejection |
| validation | stored backtests | the strategy's test-period verdict, or "not backtested" |
| reviewer | the reports | one conclusion: strong candidate, watchlist, insufficient evidence, or rejected |

- **No double counting:** the reviewer groups supportive reports by the data they read
  (technical and history both read prices, so together they count once). "Strong candidate"
  needs 2+ independent kinds of support, nothing against it, a strategy that passed its
  backtest, and a passed risk check. Disagreements are named, never averaged away.
- **Risk layer** (`RiskLimits`, changed only in code with the owner's approval): long only; a
  stop and an invalidation are required; prices must be from the latest closed session; downside
  is computed first (loss to the stop, worst 1-year overnight gap); 1% of equity at risk per
  trade, at most 15% in one position, 35% in one sector, 40% in positions with 60-day
  correlation ≥ 0.7; price ≥ $5; estimated ≥ $20M a day traded (IEX volume scaled up, an
  estimate); daily range ≤ 6% of price; no entry within 3 days of an estimated earnings date
  (last earnings 8-K + 91 days; "unknown" without 2 past filings, flagged); no new ideas when
  the paper ledger is 15% below its peak. These limits are for research ideas; the live paper
  bot keeps its own in `config.py`.
- **Output:** each run is saved as a memory record (category `research`, evidence `derived`)
  with every report inside, and written once to
  `02-Company-Research/Company-Profiles/<date> <TICKER> research.md`.
- Without SEC numbers the stock agent says "unavailable"; without news the catalyst agent says
  so. Missing data is never filled in.

## Scanner, journal and prediction tracking (phase 8)

`app/brain/scanner.py`, `journal.py`.

- **Scanner:** runs every strategy's entry rule from `swing.py` (the same code the backtest
  measured) on the latest stored day, lists the matches with each strategy's latest backtest
  verdict, and researches the top 5. Results: `05-Trade-Intelligence/Opportunity-Scanner/`.
- **Journal:** every research run with a price and a stop is written down before its outcome
  is known, whatever the verdict: a `proposals` row (thesis, evidence for and against, risks),
  its `risk_checks` row, and two `predictions`: "up after 20 trading days" (confidence = how
  often similar past setups were up, from the history agent with 30+ observations, else 0.5)
  and "never closes below the stop in 20 trading days" (0.5). The same stock, day and strategy
  is recorded once.
- **Scoring:** `journal` scores predictions once 20 trading days of prices exist; with prices
  still missing 10 days after the due date, the prediction is marked unscorable (never guessed).
  Accuracy is reported overall, by verdict, by prediction, and by stated confidence, with a
  Brier score; under 30 scored predictions it says they're too few to judge.
- **Simulated paper ledger:** only strong candidates that passed the risk check are "bought",
  at the next day's open plus 10 bps, sized at 1% risk (15% cap) of ledger equity, and sold at
  the stop (at the open if it gaps through) or after 20 trading days. These are rows in
  `trade_events`, never broker orders. Its equity, open positions and drawdown feed the next
  risk checks (sector, correlation and the 15% drawdown stop).
- Notes: `06-Performance/Prediction-Accuracy/Prediction accuracy.md` and
  `05-Trade-Intelligence/Trade-Journal/Paper ledger.md`.

## Reports and the daily run (phase 9)

`app/brain/reports.py`, `automation.py`, `scripts/server/atlas-brain.{service,timer}`.

- **Daily run** (`daily`): ingest, scan, research the top 5 into the journal, score due
  predictions and run the simulated ledger, write the notes, back up the database. Each step
  is isolated (one failing is logged, the rest still run) and logged one line per run in
  `10-System-Logs/Automation-Logs/`.
- **Timer:** installed with the other units but OFF until the owner runs `atlas-bot daily on`.
  It runs weekdays at 5:45 PM New York time (`Persistent=true`: a missed run happens at the
  next boot). `atlas-bot daily` shows the next run and the last output; `atlas-bot daily now`
  starts one; `atlas-bot daily off` stops them.
- **Notes:** a daily briefing (`01-Market-Intelligence/Daily-Market-Briefings/`: market regime,
  matches, ideas and verdicts, journal, data freshness and failures, free-source call counts),
  a weekly review on Fridays and a monthly review in the first week of the next month
  (`06-Performance/`: predictions by strategy, regime and verdict; calibration), and
  `09-Dashboards/Dashboard.md`. Patterns need 30+ scored predictions in a group before they
  mean anything, and any strategy or risk change still needs the owner's approval.

## Replay evaluation and readiness (phases 10-11)

`app/brain/evaluate.py`.

- **Replay** (`replay --days 500 --every 10 --limit 5`): re-runs the scanner and the research
  agents on every 10th trading day of the last 500 (ending 20 trading days ago), with only what
  was stored by each day: prices up to it, SEC numbers filed by it, news published by it, and
  memory recorded by it. Each researched idea is "bought" at the next open and held 20 trading
  days; results are grouped by verdict and compared with all scan matches and SPY over the same
  windows. Written to `07-Learning/Model-Evaluations/`, never into the journal, ledger or
  memory. Limits it states: the validation agent is left out (the backtests saw those dates),
  so nothing can be a strong candidate; news and SEC data only exist from when they were first
  downloaded; today's universe (survivorship bias); overlapping windows.
- **Readiness** (`readiness`, also refreshed by the daily run in
  `06-Performance/Strategy-Attribution/Paper readiness.md`): a validated strategy, 30+ scored
  live predictions, calibrated strong-candidate calls, 20+ simulated trades over ~3 months,
  profitable after costs, drawdown under 10%, and the owner's approval. The last gate is never
  automatic. Nothing places real paper orders today; live trading stays locked.

## Performance truth engine (phase 2-B)

`app/brain/truth.py`. Every idea becomes a forecast before its outcome is known, then gets scored
against real prices. Forecasts and scores are append-only; a forecast is never edited or deleted.

- **Sources.** `research` (each journal proposal), `scan` (each entry-rule match the daily run
  finds, direction up, no confidence) and `live_bot` (entry orders the paper bot actually filled,
  read from Alpaca's closed orders for the last 7 days; crypto and unfilled orders skipped).
- **Horizons.** One row per horizon: 1, 5, 20 and 60 trading days. The expected move is the
  stored 20-day history average scaled by days (only when 30+ past cases exist, otherwise empty).
  A live fill imported late only gets the horizons that had not ended yet.
- **Each row keeps** ticker, sector, strategy, market regime that day (SPY trend label),
  direction, expected move, confidence, reference price and day, stop, whether it was actionable
  (strong candidate that passed risk), evidence for and against, model and prompt version, and
  the data time.
- **Scoring** (`truth`, also in the daily run): actual return, direction right or wrong, error
  versus the expected move, and the trade result (stop checked day by day, gaps fill at the open,
  minus 0.2% costs). Rows with no prices 10 days after their horizon are marked unscorable.
- **Report** (`09-Dashboards/Intelligence Dashboard.md`): accuracy with a 95% range, average
  move, trade win rate and average trade, by source, horizon, strategy, sector, regime,
  confidence band, ticker (5+ scored) and actionable-only. Any group under 30 scored forecasts
  is labelled too small. Nothing is shown until a horizon has passed.
- **Excursions and benchmarks** (schema v11, `forecast_excursions`, filled once per scored
  forecast, older ones included on the first run): MFE and MAE (best and worst point reached,
  ended early by the stop), SPY's and the sector ETF's move over the same days, and the
  forecast's direction-signed move minus the same bet on each (stock-specific skill).
- **Trade quality** (20-day horizon only, so a forecast never counts twice): expectancy,
  profit factor, per-trade Sharpe, max drawdown of the summed trades, average MFE/MAE and vs
  SPY/sector, by source, strategy and regime. **Winners and losers** per horizon: winners'
  average MAE (risk survived) and losers' average MFE and how many were up 2%+ before losing.
- **Limits.** The older `predictions` table (2 per research idea) keeps running alongside it.
  Scan forecasts have no confidence or stop; live-bot forecasts have no expected move or stop.

## Attribution (`brain attribution`, also in the daily run)

`app/brain/attribution.py`, note `06-Performance/Attribution.md`. Reports only.
- **Strategies:** each backtest's test-period daily returns regressed on SPY's (OLS, Newey-West
  HAC standard error, 5 lags): beta, the market's share of the return, leftover alpha per year
  and its t-stat. Edge counts as "likely" only at t >= 2. Stored with the test backtest and shown
  on each strategy note.
- **Predictions** (20-day horizon, from the truth engine's excursions): each move split into
  market (same bet on SPY), sector (sector ETF minus SPY) and stock-specific (stock minus its
  ETF), averaged per source and strategy; wins and losses counted by their biggest part. The live
  paper bot's latest 20 scored entries are listed one by one.

## Execution costs (`brain costs`, also in the daily run)

`app/brain/costs.py`, note `06-Performance/Execution costs.md`. Each filled stock order of the
paper account (last 7 days in the daily run, `--days` for more) is stored once with what it is
compared with: the IEX quote midpoint when a market order was submitted, the stop price for
stop exits (gaps included), or the limit price. Slippage is in bps, positive = cost. The report
gives median, mean, 90th percentile and dollars by reference and role, the last 30 days next to
all time (a rising median means costs are drifting), and a verdict against the 10 bps a side the
backtests assume. With 30+ market fills and a median 25%+ above the model it recommends a new
`slippage_bps` for the owner to approve; it never changes a setting. Paper fills are simulated
by Alpaca and can be kinder than a real market, so treat them as a floor. Crypto fills are
skipped. Fills with no quote are kept, marked unpriced, never filled in.

## Research-side Claude layer (phase 2-H core)

`app/brain/llm.py`. The only way research code may call Claude. Separate from the live paper
bot's analyst and its $20/month cap.

- **Caps that can't be crossed.** Before each call it works out the most the call could cost
  (whole prompt plus the full output allowance) and refuses if that would pass the daily cap
  (`ATLAS_BRAIN_CLAUDE_DAILY_USD`, default $1) or the monthly cap
  (`ATLAS_BRAIN_CLAUDE_MONTHLY_USD`, default $10; 0 turns it off). Days and months are Eastern.
  At most `ATLAS_BRAIN_CLAUDE_MAX_CALLS` (default 300) calls a day, so no loop can run away.
- **Model by task.** `quick` = Haiku 5.5 (labels, short classifications), `review` = Sonnet 5.5
  (critique, rebuttal), `deep` = Sonnet 5.5 with more room. Override with
  `ATLAS_BRAIN_CLAUDE_QUICK_MODEL` / `ATLAS_BRAIN_CLAUDE_REVIEW_MODEL`.
- **Cache.** The same model, instructions and data within 7 days is answered from the database
  for free. Failed answers are never cached.
- **Failures never stop the run.** No key, caps, rate limits (the SDK retries twice with
  backoff), timeouts, refusals, cut-off or non-JSON answers all come back as a result with a
  reason, and the caller uses its rules. A refused key, or 3 failed calls in one run, pauses
  Claude for the rest of that run.
- **Logged.** Every attempt (also refused and cached ones) goes into `llm_calls`; calls that
  reached the API are also in `api_usage` with their cost. `ATLAS_BRAIN_CLAUDE=off` turns the
  research side off even with a key.
- **Untrusted text.** Data is sent inside `<data>` tags, and the instructions say it is never
  to be followed and nothing may be invented.
- **Report.** `claude` prints spend and calls by agent and writes
  `09-Dashboards/Claude usage.md` (also refreshed by the daily run). `claude --check` makes one
  tiny Haiku call (well under $0.001) to prove the key works.
- **Users.** The adversarial reviewer and its rebuttal (phase 2-C).

## Adversarial reviewer (phase 2-C)

`app/brain/adversary.py`, run by `research_and_record` (so by `research`, `scan` and the daily
run; never by replays).

- **Who gets reviewed.** Every idea with a trade proposal that the agents did not already
  reject (strong candidate or watchlist). At most `ATLAS_BRAIN_ADVERSARY_MAX` (default 5)
  Claude reviews a day, inside the research spend caps.
- **Independent.** A Sonnet call that sees the thesis (side, entry, stop, hold, strategy, the
  supportive agents' arguments) and every agent's facts and warnings, plus the worst outcomes
  among the most similar past setups. It does **not** see the verdict, the agents' stances or
  any confidence.
- **What it must answer.** Nine checks (contradicting evidence, priced in, hidden risks,
  technical deterioration, weaker fundamentals, unfavourable regime, misleading history,
  outdated information, sources not independent), each yes/no/unclear with the fact behind it;
  then the six required answers: strongest argument against, most important overlooked risk,
  evidence that would invalidate the thesis, alternative interpretation, similar past failures
  (only from the data), and reject / monitor / further review. Generic bearish text is not
  allowed; weak objections must be marked minor.
- **Rebuttal.** When objections are substantial, the research side answers once (a second call
  that does see the verdict): accept, partly or dispute each objection, then a revised view
  (unchanged, weaker, abandon).
- **No forced consensus.** Both texts are kept in `adversarial_reviews` and in the research note.
  Only two one-way effects: a strong candidate becomes watchlist while the reviewer recommends
  reject or further review; if the rebuttal abandons the thesis, the idea becomes rejected. The
  journal, ledger and truth engine get the verdict after the review. The reviewer never
  upgrades an idea and never touches the risk check.
- **Fallback.** No key, a cap, an API error or the daily limit: a rule-based review fills the
  same fields from the agents' own warnings, is labelled "not an independent review" and never
  changes the verdict.
- **Notes.** Each research note gets "Adversarial review" and "Research side's rebuttal"
  sections; `05-Trade-Intelligence/Trade-Proposals/Adversarial reviews.md` lists the last 30
  days (reviewer, recommendation, verdict before and after, rebuttal, cost).
- **Limits.** Prompts are untested against the live API until the first server run; whether
  the reviewer's rejections actually avoid losers is only measurable once the truth engine
  has scored enough reviewed ideas (30+).

## Strategy promotion (phase 2-D)

`app/brain/promotion.py`, run with `promote` (all strategies, or one by name) after `backtest`.
Each assessment walks the stages in order, stores one row per stage in `strategy_stages`
(append-only) and stops at the first stage not passed. "Waiting" means the evidence doesn't
exist yet; "failed" means it exists and falls short.

1. **Idea**: hypothesis, when it should work and when it should fail are written down.
2. **Initial backtest**: the stored in-sample (train) run has 30+ trades and a profit after
   costs.
3. **Robustness**: the validation verdict out of sample (30+ trades, profit, profit factor
   1.1+, Sharpe at least SPY's, drawdown at most 1.5x SPY's); money made in at least half the
   market regimes; walk-forward profitable, Sharpe at least SPY's, 60%+ of windows profitable.
   Only then the extra runs on the test period: 2x and 3x slippage (2x must stay profitable with
   profit factor 1.0+) and each numeric setting plus the ATR stop moved 25% down and up (all
   must stay profitable). These runs are stored as backtests marked `promotion:` and never
   count as the strategy's own results.
4. **Paper trading**: the strategy's scanner matches as scored by the truth engine at 20
   trading days: 30+ scored over 60+ days, profitable after 0.2% costs on average, and better
   than SPY over the same windows. Entry is the signal day's close; live fills would differ.
5. **Promotion review**: Sharpe at least the median of the other strategies' latest test runs,
   walk-forward return at least SPY's over the same windows; the rank by Sharpe is shown.
6. **Approved research strategy**: only `promote NAME --approve --by NAME`, and only straight
   after a passed review (a database check refuses approvals not made by an owner). Approval
   is a record; it never changes the live bot or its configuration. If a later assessment
   falls short, the approval is reported as lapsed and kept.

The board is `04-Strategies/Promotion board.md` (also refreshed by the daily run): furthest
stage per strategy, what's missing, and the last 90 days of decisions. A high return on its own
never promotes anything.

## Research quality (phase 2-F)

`app/brain/quality.py`, run for each stock before it is researched (`research_and_record`).

- **Labels.** Up to 15 unlabelled news stories from the research window get: claim type (fact,
  opinion, rumor, analysis, unclear), the key claim, the event date if the text gives one, and
  whether it can be verified. One Haiku call per stock through `llm.py` (at most
  `ATLAS_BRAIN_QUALITY_MAX`, default 10 stocks a day, well under a cent each); otherwise keyword
  rules, marked as such. Stored append-only in `record_quality`; the newest label per story is
  used.
- **Done by code, never by a model.** Primary-source confirmation: a company filing on the same
  stock within 3 days. Freshness: retrieval lag (publication to retrieval), age on the research
  day ("stale" after 3 days), and event date vs publication ("old event" when re-reported more
  than 7 days later).
- **Conflicts.** Factual contradictions Haiku finds become `contradicts` links between the two
  records (opinions that differ are not conflicts).
- **Independent confirmation.** Only filings and news reports count as evidence. Model output,
  these labels and the system's own research (`derived`) never do; extra outlets for the same
  story stay one piece of evidence.
- **Used by the catalyst agent.** Opinions and rumors no longer move the headline tone; each
  listed story shows its label ("[reported, rumor, unverifiable]", "confirmed by a filing");
  warnings for mostly unverifiable news, stale or re-reported stories, and conflicting
  reports. The adversarial reviewer sees all of it.
- **Dashboard.** `09-Dashboards/Research quality.md`: claim types, filing-confirmed share,
  unverifiable share, stale and re-reported share, conflicts, median retrieval lag, and per
  source. Refreshed by the daily run and `quality`.
- **Limits.** Source reliability scores are still fixed per source, not learned from outcomes;
  only news for researched stocks is labelled.

## Portfolio risk (phase 2-G)

`app/brain/portfolio.py`. Stress tests on the whole book from stored daily prices only.

- **Market shock.** SPY -10%; each position moves by its 1-year beta to SPY. Under 60 days of
  prices: beta 1.5 assumed for longs, 0 for shorts (the worse case), with a warning.
- **Sector shock.** Each sector -20% on its own; the worst one is reported with sector exposure.
- **Event concentration.** Gross exposure with earnings estimated within 7 days (from past SEC
  8-K 2.02 dates), plus stocks whose earnings date is unknown.
- **Volatility.** 1-day 95% value at risk (60 days of returns, today's weights) and the worst
  5-day loss today's positions would have had over the last year.
- **All gaps at once.** Every position gaps by its worst 1-year overnight gap: warning only.
- **Limits** (`PortfolioLimits`, % of equity): SPY -10% loss 12, sector -20% loss 7, earnings
  this week 20, 1-day VaR 3, worst 5 days 12. Changed only in code with the owner's approval.
- **Pre-trade check.** The risk agent adds each sized proposal to the simulated ledger and
  rejects it when that creates a breach, or deepens one that already exists. It takes no
  confidence, score or verdict: a strong idea gets no extra room. It only ever adds rejections.
- **Live paper account.** `portfolio` and the daily run also assess the Alpaca paper account
  (stocks only), read only and report only: the live bot keeps its own limits.
- **Stored** append-only in `portfolio_risk`; dashboard `09-Dashboards/Portfolio risk.md`.
- **Limits of the method.** Betas and volatility come from the past and understate crashes
  when correlations jump; earnings dates are estimates; options and crypto aren't covered.

## Dashboards (phase 2-I)

`app/brain/dashboards.py`, rewritten by every daily run and by `dashboards`. Every number is
read from stored records; where there are none the page says so instead of estimating.

- **Master Dashboard** (`09-Dashboards/Master Dashboard.md`): "Needs attention" (portfolio
  limits broken, Claude off or near a cap, missing or stale prices, a daily run with failed
  steps, database check problems, a strategy waiting for the owner's decision), then one row
  per area (forecasts, strategies, simulated ledger, research and live risk, Claude spending,
  news quality, system) linking to its detailed page.
- **Intelligence Dashboard**: forecast accuracy, from `truth.py` (phase 2-B).
- **Strategy Dashboard**: per strategy, the latest test-period backtest (return, Sharpe vs
  SPY, trades, drawdown, verdict), its promotion stage, and how its scan forecasts actually
  did (count, direction right, average trade), with "too few" under 30.
- **System Dashboard**: data freshness (prices, news, filings, macro, short interest), outside
  service calls and failures over 7 days, errors over 7 days, the last daily run, database
  size, schema, integrity check, row counts, meaning-search coverage and backups.

## End-to-end tests and the stale-price guard (phase 2-J)

`tests/test_brain_integration.py` runs the whole daily cycle with no network (a local fake
answers Claude requests by schema) in these cases:

- Claude working and disagreeing: the reviewer rejects, the research side abandons, and the
  verdict becomes rejected.
- A Claude outage: the run pauses Claude after 3 errors, and rules take over without
  changing any verdict.
- The daily spending cap hit: no call reaches the API and the run still finishes.
- No API key at all: every step runs on rules.
- A failing download step: the failure is isolated and reported.
- Stale prices.
- A second run on the same day, then a later day: rows are only ever added, and the day's
  forecasts, ideas and predictions are not duplicated.

**Stale-price guard.** If the newest stored prices are older than the latest closed session,
the daily run now skips research. It records `stale_prices` and logs a warning, and the
Master Dashboard flags it. Before this, a failed download meant the run researched old prices
as if they were today's.

## Swing backtester and validation (phase 7)

`app/brain/swing.py` (strategies and simulator), `validation.py`, `metrics.py`.

**Strategies** (each documents its hypothesis, when it may work or fail, and its rules):
momentum, trend_following, breakout, pullback, mean_reversion, relative_strength,
sector_rotation (sector ETFs, monthly), pead (post-earnings drift, using SEC 8-K 2.02 filing
days), plus:
- **earnings_surprise** (both sides): the day after a 10-Q/10-K, a diluted-EPS change vs a
  year earlier that is 2+ standard deviations from its usual size (SUE, from SEC numbers
  filed by that day). Buy if the price is above its 50-day average, short a big miss below
  it. Needs the `facts` step for the companies.
- **confluence**: buys when 2+ of the long strategies fire on the same stock the same day.
- **short_breakdown, short_trend, short_weak**: short-side mirrors of breakout, trend and
  momentum, so the backtest can make money in falling markets.
- **long_short_trend** (both sides): trend_following buys plus short_trend shorts.

1% of equity at risk to the stop, at most 15% per position, 8 positions. Shorts set aside
cash equal to the sale, pay a 1%/year borrow fee, and their stop sits above the entry (a
gap up fills at the open). The daily scanner and research stay long-only: short strategies
are backtested, not yet turned into ideas.

**FINRA short interest** (`short_interest` ingest step, no key): twice-monthly short
positions per stock from FINRA's public files, shown in research reports (days to cover;
8+ is flagged as heavily shorted). Only data published by a day is used for that day.

**Honesty rules in the simulator:** indicators use only past data; signals at a close are
filled at the next open plus slippage (10 bps a side by default); a stop the price gaps
through fills at the open; if a day touches both stop and target, the stop counts; no
margin. Tests check each rule, including that rewriting future prices can't change past
trades.

**Validation** (`python -m app.brain backtest`): the usable history (after the first 200
days) is split 60/20/20 into train, validation and test, and a walk-forward run (tune on
252 days, trade the next 63, step 63) with at most 9 parameter combinations. The test period
is split by SPY regime (up/down x calm/volatile). The verdict is "validated" only if, out of
sample: 30+ trades, positive after costs, profit factor >= 1.1, Sharpe >= buy-and-hold SPY,
drawdown <= 1.5x SPY's, and it passes the luck check below. Passing means "worth
paper-testing", nothing more, and never changes live trading. Every run is stored in `backtests` (with its full config and code version) and
the strategy in `strategy_versions`; notes go to `04-Strategies/` in the vault.

**Luck check** (`significance.py`, multiple-testing guard): the more strategies and
settings are tried, the better the best one looks by chance. Every test period gets:
- a **deflated Sharpe** (Bailey & Lopez de Prado): the chance the true Sharpe beats what
  luck alone would reach after N tries, where N counts every strategy version ever stored in
  `backtests` times its walk-forward grid (promotion's stress runs don't count). Needs 95%+.
- a **paired block bootstrap** (2,000 resamples, 20-day blocks, fixed seed): the 95% range
  of (strategy Sharpe minus SPY's). Its low end must be above zero.
- **Monte Carlo bands** from the same resamples: bad-case (5th percentile) return and
  95th-percentile max drawdown, shown on the strategy note (report only, not a gate).

Results are stored in the test backtest's metrics, printed by `brain backtest`, and shown
under "Luck check" on each strategy note. Older stored backtests have no luck check, so they
read "not validated" until `brain backtest` runs again.

Metrics: total and annual return, max drawdown, Sharpe, Sortino, profit factor, win rate,
average win and loss, expectancy, trades, average hold, turnover, exposure, costs, and the
same numbers for SPY buy-and-hold.

## What needs no key, and what is not available

Works with what Atlas already has: Alpaca paper data (IEX feed), SEC EDGAR (needs a
`SEC_USER_AGENT` name and email, not a key), Yahoo and Google News RSS, FRED public CSV files,
TraderMonty breadth CSVs.

Not available without a paid plan or a key: a reliable forward earnings calendar, analyst
estimates and revisions, consolidated (SIP) volume, reliable options data, AI-written research
(`ANTHROPIC_API_KEY`), and embedding-based search. These are reported as unavailable, never
guessed.
