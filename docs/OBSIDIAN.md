# The bot's memory in Obsidian

The bot writes what it does and what it has learned as notes in a private GitHub repo,
`atlas-vault`. You open that repo in Obsidian on your Chromebook, read the notes, and steer the
bot by editing one note, **Bot rules**. The bot keeps its own working files on the server too,
so a deleted or broken note can never stop it from trading.

| Note | Who writes it | What's in it |
|---|---|---|
| `Status.md` | bot (rewritten every cycle) | last cycle, equity, today's result, the strategy scorecard |
| `Self-adjustments.md` | bot (rewritten every cycle) | practice results, patterns it acts on, and every change it made to its own strategies, with the reason |
| `Journal/<date>.md` | bot (adds lines) | every order placed, every failure, analyst rejections, prediction trades |
| `Bot rules.md` | **you** | `## Never buy` tickers (no new trades in them) and `## Notes for the analyst` |
| `My notes/` (or any note of yours) | **you** | anything: ideas, lessons, why you like or distrust a stock. The bot reads them (see "Your notes as the bot's second brain") |
| `Trading-Brain/07-Learning/Lessons.md` | bot (daily) | lessons from how predictions and trades really turned out |

Sync: the server pushes and pulls about every 15 minutes (`ATLAS_VAULT_SYNC_MINUTES`).
Obsidian does the same on your Chromebook with the Obsidian Git plugin.

## 1. Connect the server (once, about 3 minutes)

On the Chromebook, open the Linux Terminal and log in to the server:

    ssh -i ~/oracle.key ubuntu@<server IP>

Then run:

    atlas-bot update
    atlas-bot vault

It prints a long line starting with `ssh-ed25519`. Open the link it shows
(`github.com/<you>/atlas-vault/settings/keys/new`), paste that line in **Key**, type
`Oracle bot` as the title, tick **Allow write access**, click **Add key**, and press Enter in
the terminal. That key can only reach the vault repo. When it says **Done**, the bot is writing
notes. Type `exit` to leave the server.

## 2. Get the vault on your Chromebook (once)

In the Linux Terminal (not on the server):

    git config --global credential.helper store
    git clone https://github.com/<you>/atlas-vault ~/atlas-vault

When it asks, the username is your GitHub name and the **password is a GitHub token**, not
your GitHub password. A classic token with the `repo` box ticked works
(github.com/settings/tokens). Git remembers it after the first time.

## 3. Open it in Obsidian (once)

1. Install Obsidian for Linux from obsidian.md/download. Most Chromebooks take the `.deb`
   (double-click it in the Files app, under *Linux files*). If `dpkg --print-architecture`
   prints `arm64`, use the ARM AppImage instead.
2. Start Obsidian, choose **Open folder as vault**, and pick `atlas-vault` in your Linux home
   folder.
3. Settings → Community plugins → Turn on → Browse → search **Git** (by Vinzent) → Install →
   Enable.
4. In the Git plugin's settings set **Auto commit-and-sync interval** to `10` and turn on
   **Pull on startup**.

## 4. Dark trading-app dashboards (once, 1 minute)

The bot writes `Trading-Brain/09-Dashboards/Trading Dashboard.md`: stat tiles, P&L and
drawdown charts, daily bars, a calendar, strategy cards and recent trades, all from the live
paper account. No plugins needed. It also puts the style file in
`.obsidian/snippets/atlas-dashboard.css`.

1. In Obsidian, use the Git plugin's **Pull** (or wait for the next pull) so the new files arrive.
2. Settings → Appearance → set **Base color scheme** to **Dark**.
3. Same page, scroll to **CSS snippets** → click the refresh icon → turn on **atlas-dashboard**.
4. Open **Trading Dashboard** and switch to Reading view (the book icon top right, or Ctrl+E).

It refreshes with the daily run, or right away with `atlas-bot brain dashboards` on the server.

## Steering the bot

Open **Bot rules** and write under the headings (keep the headings as they are):

    ## Never buy

    - TSLA
    - GME (too wild)

    ## Notes for the analyst

    Be careful with tiny biotech stocks.

Never-buy only blocks new trades; the bot still sells what it holds. Analyst notes are used only
when the Claude analyst is on (an `ANTHROPIC_API_KEY` in `atlas-bot settings`). The analyst can
only reject or shrink trades, so notes can't make the bot trade more.

## Your notes as the bot's second brain

Before each new trade, the Claude analyst gets what the bot remembers about that stock from
**two memories**:

1. **Its own research memory** (`brain.db` on the server): the research agents' latest verdict
   on the stock, lessons from `Lessons.md` for that strategy, how its earlier trades and
   forecasts on that stock did, and stored news from the past week.
2. **Your Obsidian notes**: any note you wrote that mentions the stock as `$NVDA`, lists it under
   `ticker:` / `tickers:` properties, or is named after it (`NVDA.md`). Notes that name no stock
   are shown as general notes. These are read straight from the vault, so a new note counts
   after the next sync (about 15 minutes).

Every evening the research run also copies your notes into the research memory (so the research
agents use them too, with meaning-based search), and rewrites `Lessons.md` from scored results.
When the research Claude budget allows (about $0.002 a day, inside the $1/day research cap),
Claude adds up to 7 plain "key lessons" that combine the numbers with your notes.

Notes are advice, not commands: they can make the analyst shrink or reject a trade, never add
one, enlarge one or touch a stop or limit. Text in a note that tries to give orders is ignored.

Commands on the server: `atlas-bot brain vault` reads your notes now and shows which stocks each
one is about; `atlas-bot brain lessons` rebuilds `Lessons.md`. `ATLAS_RECALL=off` in
`atlas-bot settings` stops the live analyst from reading memory.

## If something looks stuck

- `atlas-bot logs` on the server shows `vault sync:` lines when a sync fails, with the reason.
- If you and the bot change the same lines of a bot note, the bot's version wins. Edit only
  **Bot rules** (the bot never writes it) and add any notes of your own as new files.
