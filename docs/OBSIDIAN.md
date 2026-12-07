# The bot's memory in Obsidian

The bot writes what it does and what it has learned as notes in a private GitHub repo,
`atlas-vault`. You open that repo in Obsidian on your Chromebook, read the notes, and steer the
bot by editing one note, **Bot rules**. The bot keeps its own working files on the server too,
so a deleted or broken note can never stop it from trading.

| Note | Who writes it | What's in it |
|---|---|---|
| `Status.md` | bot (rewritten every cycle) | last cycle, equity, today's result, the strategy scorecard |
| `Journal/<date>.md` | bot (adds lines) | every order placed, every failure, analyst rejections, prediction trades |
| `Bot rules.md` | **you** | `## Never buy` tickers (no new trades in them) and `## Notes for the analyst` |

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

## If something looks stuck

- `atlas-bot logs` on the server shows `vault sync:` lines when a sync fails, with the reason.
- If you and the bot change the same lines of a bot note, the bot's version wins. Edit only
  **Bot rules** (the bot never writes it) and add any notes of your own as new files.
