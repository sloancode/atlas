"""Trading Brain: research memory and decision records next to the Atlas paper bot.

Research only. Nothing in this package places orders or changes the bot's rules
(`app.services.trading.config.LIVE`). See docs/TRADING_BRAIN.md.

Layers:
    config    where the database and notes live, and the operating mode
    db        the SQLite file: schema, append-only rules, backups
    memory    memory records with sources, versions, flags and links
    activity  activity log and API usage counts
"""
