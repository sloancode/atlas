"""Strategy + risk configuration.

Owner's choices (2026-11-27): trade often, long AND short, any liquid US stock, news + price
patterns, bigger positions, sole goal profit. PAPER ONLY: the $100k Alpaca paper account is for
training and testing this strategy. Limits below were approved by the owner ("as proposed").
"""

from dataclasses import dataclass, replace

# Leveraged / inverse ETFs (2x-3x daily): they can jump 20-40% overnight on a 7-13% index move.
LEVERAGED_ETFS = frozenset(
    "TQQQ SQQQ SOXL SOXS UPRO SPXU SPXL SPXS TNA TZA LABU LABD FAS FAZ TECL TECS FNGU FNGD "
    "NVDL NVDS TSLL TSLQ TSLZ MSTU MSTX MSTZ CONL NAIL UVXY SVXY UCO SCO BOIL KOLD YINN YANG "
    "QLD SSO TMF TMV DPST URTY SDOW UDOW GUSH DRIP JNUG JDST NUGT DUST AMDL BITX ETHU".split()
)


@dataclass(frozen=True)
class BotConfig:
    # --- Risk (owner-approved, enforced in code) ---
    risk_per_trade_pct: float = 1.0  # equity lost if a new trade hits its stop (before gaps)
    max_position_pct: float = 25.0  # of equity, per position at entry
    max_gross_pct: float = 150.0  # longs + shorts market value, as % of equity (margin)
    max_positions: int = 12
    max_new_trades_per_day: int = 20
    daily_loss_cap_pct: float = 3.0  # down this much vs yesterday's close: no new trades today
    drawdown_pause_pct: float = 15.0  # this far below peak equity: no new trades until reviewed
    # Stay paused after such a drop even if equity recovers a bit, until a new equity high or
    # the owner sets ATLAS_DRAWDOWN_RESET_DATE (days before it are ignored). Window: 3 months.
    drawdown_latch: bool = True
    min_equity_for_day_trading: float = 26_000.0  # US pattern-day-trader rule needs >= $25k
    allow_short: bool = True
    # Open new positions only for these signal kinds (learning.KINDS codes); None = every kind.
    # Other kinds still manage and exit what they already hold. See LIVE below.
    entry_kinds: frozenset[str] | None = None
    skip_leveraged_etfs: bool = False  # True: never open LEVERAGED_ETFS
    # --- Universe filters (any US stock that passes) ---
    min_price: float = 5.0
    # Alpaca's free data is the IEX feed, which sees ~2-3% of US volume: $1M/day on IEX is
    # roughly $35-50M/day consolidated. Daily bars and snapshots must both use feed=iex.
    min_avg_dollar_volume: float = 1_000_000.0
    # Screener / mover candidates (not news or held symbols) are dropped before the scan unless
    # they trade at >= this price and did >= this dollar volume yesterday (same feed as above).
    screener_min_price: float = 5.0
    screener_min_dollar_volume: float = 1_000_000.0
    # One headline or filing may open at most this many new positions per run.
    max_entries_per_story: int = 2
    # --- Signals ---
    min_news_score: int = 1  # |score| from the headline read, scale -2..+2
    news_pattern_points: int = 3  # of 5 price checks needed to confirm a news trade
    momentum_pattern_points: int = 5  # all 5 needed to trade on price alone (no news)
    gap_pct: float = 2.0  # move vs previous close that counts as a real move
    rel_volume: float = 1.5  # today's volume vs a normal day at this time of day
    breakout_days: int = 20
    # --- Orders and exits ---
    atr_days: int = 14
    stop_atr_mult: float = 0.5  # stop distance = 0.5 x daily ATR ...
    min_stop_pct: float = 1.5  # ... but at least 1.5% ...
    max_stop_pct: float = 6.0  # ... and at most 6% from the entry price
    target_r: float = 2.0  # take-profit at 2x the stop distance
    fallback_stop_pct: float = 5.0  # stop for a position that somehow has none
    max_hold_days: int = 3  # close a position after this many days unless it is up
    stale_min_gain_pct: float = 1.0  # "up" means at least this unrealized gain
    cooldown_minutes: int = 30  # no new entry in a symbol traded this recently
    one_entry_per_day: bool = False  # True: never re-enter a symbol already entered today
    # No new entry in a stock within this many days of its last fill, buy or sell (0 = off).
    reentry_wait_days: int = 0
    # At most this many stocks from one theme at a time (0 = no limit). Two stocks share a theme
    # when their daily returns, after taking out SPY's move, have a correlation of theme_corr or
    # more over the last theme_days days (planner.theme_corr).
    max_per_theme: int = 0
    theme_corr: float = 0.6
    theme_days: int = 25
    # True: close a stock position opened by a strategy that is no longer in entry_kinds
    # (leftovers from older rules) instead of waiting for its stop or the max_hold_days rule.
    close_switched_off: bool = False
    first_entry_et: str = "09:45"
    last_entry_et: str = "15:30"  # no new entries in the last half hour
    order_prefix: str = "atlasn"
    # --- Learning (learning.py): size each signal kind by its last finished trades ---
    learn_window: int = 20  # most recent finished trades per kind that count
    learn_min_trades: int = 5  # below this, a kind trades at full size while it learns
    # --- Crypto, around the clock (owner asked to trade all hours, 2026-11-27) ---
    # Alpaca crypto is long-only and cash-only (no shorting, no margin); fees ~0.15-0.25%/side.
    crypto_pairs: tuple[str, ...] = (
        "BTC/USD",
        "ETH/USD",
        "SOL/USD",
        "XRP/USD",
        "DOGE/USD",
        "AVAX/USD",
        "LINK/USD",
        "LTC/USD",
        "BCH/USD",
        "DOT/USD",
        "UNI/USD",
        "AAVE/USD",
    )
    crypto_max_position_pct: float = 10.0  # of equity, per coin
    crypto_max_total_pct: float = 30.0  # of equity, all coins together
    crypto_ema_fast: int = 20  # hourly bars
    crypto_ema_slow: int = 50
    crypto_breakout_bars: int = 24  # new 24-hour high
    crypto_max_24h_gain_pct: float = 20.0  # don't chase anything up more than this in 24h
    crypto_stop_atr_mult: float = 2.0  # stop distance = 2 x hourly ATR ...
    crypto_min_stop_pct: float = 2.0  # ... at least 2% ...
    crypto_max_stop_pct: float = 8.0  # ... at most 8%
    crypto_cooldown_minutes: int = 60
    crypto_min_order_usd: float = 500.0  # skip crumbs left under the caps
    # Wider crypto universe: tradable USD pairs from Alpaca's asset list, kept if they did at
    # least this much dollar volume over the last 24 closed hourly bars (Alpaca's own venue),
    # most liquid first, at most crypto_max_pairs. Falls back to crypto_pairs above on error.
    crypto_discover: bool = True
    crypto_min_24h_dollar_volume: float = 1_000_000.0
    crypto_max_pairs: int = 20
    # --- More strategies (strategies.py, 2026-11-30): run side by side, each scored alone ---
    # Dip buy "rl": a stock in an uptrend (last close above its 20-day average) that fell at
    # least dip_pct today on no bad news and is back above today's VWAP -> buy the bounce.
    dip_buy: bool = True
    dip_pct: float = 3.0
    # Fade short "fs": a stock up at least fade_gap_pct today with no news that has turned
    # below its open and VWAP on real volume -> short the fade (shortable, easy to borrow only).
    fade_short: bool = True
    fade_gap_pct: float = 4.0
    reversion_target_r: float = 1.5  # these two take profit sooner: 1.5x the stop distance
    # Money allocation between strategies (see strategies.py for the rules)
    alloc_window: int = 20  # last finished trades per strategy that count
    alloc_min_trades: int = 5  # below this a strategy is "learning" ...
    alloc_learning_mult: float = 0.5  # ... and trades at half size
    alloc_min_mult: float = 0.25  # smallest size for a weak strategy (never zero unless paused)
    alloc_pause_trades: int = 10  # a strategy needs this many trades before it can be paused
    alloc_pause_profit_factor: float = 0.8  # paused if losing on average and PF below this
    alloc_pause_days: int = 5  # pause length after its last finished trade
    # Judge a strategy without its best N trades, so a couple of lucky wins can't raise its size.
    alloc_ignore_best: int = 0
    # Most a strategy's size multiplier may grow per finished trade (0 = no limit). Cuts are
    # always immediate.
    alloc_step_up: float = 0.0
    # Size while "paused". 0 = no new trades at all. LIVE trades small instead (owner, 2026-12-07:
    # with one strategy switched on, a full pause left the paper bot idle for a week).
    alloc_pause_mult: float = 0.0
    # True: the daily-loss and drawdown brakes cut new trades to alloc_pause_mult size instead
    # of stopping them (paper: keep learning).
    soft_risk_brakes: bool = False
    # Paper only: the Claude analyst gives its verdict (journal + order reason) but does not
    # block or shrink trades, so the bot keeps learning and we can later check whether the
    # trades it disliked really did worse. Owner's choice, 2026-12-08.
    analyst_advise_only: bool = False
    # When the analyst is followed: 0 = a rejected entry is dropped; above 0 = it still trades
    # at this fraction of its size (paper: keep learning). Owner's choice, 2026-12-11.
    analyst_reject_mult: float = 0.0
    alloc_min_cap_share: float = 0.15  # each live stock strategy may use >= 15% of max gross
    alloc_max_cap_share: float = 0.6  # ... and at most 60%
    # Only strategies in entry_kinds share the exposure budget (False = old behaviour, where
    # switched-off strategies kept a share they could never use).
    budget_live_only: bool = True
    # --- Self-adjusting (adapt.py): practice trades, patterns, strategies on/off ---
    # The bars below come from a simulation of bots with no edge at all, deciding every day for six
    # months: at 2 / 2.5 / 2 standard errors 1 in 4 wrongly switched a strategy on and they made
    # ~20 size changes each; at 2.5 / 3 / 2.5 it was 1 in 20 and ~7.
    adapt: bool = False
    # Strategies the bot may switch on and off by itself. Crypto breakouts ("cb") stay out:
    # the owner switched them off on 2026-12-23.
    adapt_kinds: frozenset[str] = frozenset({"ml", "ms", "ns", "rl", "fs"})
    adapt_days: int = 90  # practice trades older than this no longer count
    adapt_cost_pct: float = 0.2  # round-trip cost taken off each practice trade, % of its value
    # A pattern needs this many trades and days, on both sides of the comparison ...
    adapt_pattern_trades: int = 12
    adapt_pattern_days: int = 6
    # ... and a difference this many standard errors wide (more to trade bigger than smaller).
    adapt_bad_z: float = 2.5
    adapt_good_z: float = 3.0
    adapt_bad_mult: float = 0.5
    adapt_good_mult: float = 1.5  # the total size multiplier still never exceeds 1.0
    # Switching a strategy on: practice trades, days, and average profit in standard errors.
    adapt_on_trades: int = 40
    adapt_on_days: int = 15
    adapt_on_z: float = 2.5
    adapt_on_mult: float = 0.25  # largest size multiplier for a strategy it switched on itself
    adapt_off_trades: int = 20  # after this many trades since then, a negative average ends it


DEFAULT = BotConfig()

# What the automatic runner trades with. Owner's switch, 2026-12-01, after the 12-month backtest
# (Dec 2025-Nov 2026): these rules made +19.8% (worst drop 7.2%) vs -37.7% for DEFAULT, SPY +8.3%;
# in the last 4 months alone they were flat (-0.2%), so they must still prove themselves on paper.
LIVE = replace(
    DEFAULT,
    # Only buy on good news (no shorts, momentum, dip, fade). Crypto came back on 2026-12-07 so the
    # paper bot keeps learning around the clock. 2026-12-23: crypto breakouts ("cb") off again
    # (owner): 5 of 28 rose, about -$2.1k with fees. Good-news crypto buys ("cn") stay on.
    entry_kinds=frozenset({"nl", "cn"}),
    skip_leveraged_etfs=True,  # no 2x/3x funds
    one_entry_per_day=True,  # no same-day re-buy (SLGL x3 on 2026-12-01; 12-mo test: no change)
    # 2026-12-23 loss review (owner chose all three):
    reentry_wait_days=3,  # USAR: sold at its target, bought back an hour later, stopped out
    max_per_theme=1,  # MP and USAR (rare earths) hit their stops two minutes apart
    # Two big wins took news buys from 1/4 to full size in a day; now that takes at least 15
    # finished trades. Judging without the best 2 trades (alloc_ignore_best=2) was undone on
    # 2026-12-24: news buys earn their money on a few big winners, so it held them at 1/4 size
    # (12-month replay: +2.0% with it, +14.9% without; the same, about -3%, since August).
    alloc_step_up=0.05,
    close_switched_off=True,  # 2026-12-03: $42k of old-rule shorts were still open
    stop_atr_mult=1.0,  # stops 1x daily ATR away ...
    max_stop_pct=8.0,  # ... at most 8%; risk per trade stays 1%, so positions are smaller
    alloc_pause_mult=0.25,  # a losing strategy keeps trading at 1/4 size instead of stopping
    soft_risk_brakes=True,  # daily-loss / drawdown brakes: 1/4 size instead of no trades
    # 2026-12-11: advice-only week showed the analyst's calls were right (trades it would reject
    # lost $1,476, 2 of 11 won; following it: about -$580 instead of -$2,874). Owner: follow its
    # shrinks again; rejected trades still go through at 1/4 size so the bot keeps learning.
    analyst_advise_only=False,
    analyst_reject_mult=0.25,
    # 2026-12-08: crypto stops were ~2.5% and got hit by normal swings (AAVE, Dec 8). Wider stop;
    # size is still 1% risk per trade and the 10%-per-coin cap, so most coins keep their size.
    crypto_stop_atr_mult=3.0,
    crypto_min_stop_pct=4.0,
    adapt=True,  # 2026-12-23: owner wants it to adjust strategies and spot patterns itself
)
