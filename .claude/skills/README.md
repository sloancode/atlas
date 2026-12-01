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
