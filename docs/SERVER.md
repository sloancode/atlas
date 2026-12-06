# Always-on server (free): the bot reacts in seconds

Instead of GitHub Actions starting the bot every 5 minutes, the bot can live on a small free
server and never stop. It then:

- runs a full cycle **every 60 seconds** (same planner, same rules, same risk limits as before),
- listens to **Alpaca's live news stream** and runs a cycle within seconds of a new headline,
- listens to the paper account's **order updates** and re-plans right after a fill,
- runs the **daily buzz check** on weekdays at about 7:17 AM New York time,
- **updates itself** from GitHub `main` every 30 minutes, so merged changes reach it like before.

Code: `backend/app/services/trading/server.py`. Server files: `scripts/server/`.
It changes no trading logic: every decision still comes from `engine.run`.

## Before you start: don't run the bot twice

When the server is running, GitHub Actions must stop trading, or every trade could happen twice:

1. **cron-job.org**: open your job for the bot and switch it off (pause/disable).
2. **GitHub**: repo -> **Actions** -> **Paper trading bot** -> **...** (top right) ->
   **Disable workflow**. (To go back to GitHub later: Enable workflow, turn cron-job.org on,
   and run `atlas-bot stop` on the server.)

Leave "Daily buzz check" and the backtest workflows alone; they don't trade.

## 1. Make a free Oracle Cloud account

1. Go to <https://www.oracle.com/cloud/free/> and click **Start for free**.
2. Pick a **Home Region** close to you (you can't change it later).
3. Oracle asks for a card to check you're a real person. Always Free machines are not charged.

## 2. Create the server

1. In the Oracle Cloud console, open the menu (top left) -> **Compute** -> **Instances** ->
   **Create instance**.
2. **Name**: `atlas`.
3. **Image and shape** -> **Edit**:
   - Image: **Change image** -> **Canonical Ubuntu** -> **24.04** -> Select.
   - Shape: **Change shape** -> **Ampere** -> **VM.Standard.A1.Flex**, 1 OCPU, 6 GB memory.
     If it says "out of capacity", pick **Specialty and previous generation** ->
     **VM.Standard.E2.1.Micro** instead (smaller, also free, works fine).
4. **Add SSH keys**: choose **Generate a key pair for me** and click **Save private key**.
   A file like `ssh-key-2026-12-01.key` downloads. Keep it safe; it's the key to the server.
5. Click **Create**. When the status says **Running**, copy the **Public IP address**.

## 3. Connect from the Chromebook

1. In the **Files** app, drag the downloaded `.key` file into **Linux files**.
2. Open **Terminal** and type (put your IP in place of `IP`):

   ```bash
   chmod 600 ~/ssh-key-*.key
   ssh -i ~/ssh-key-*.key ubuntu@IP
   ```

   Type `yes` when it asks about the fingerprint. You're now on the server.

## 4. Install the bot (one command)

On the server, paste:

```bash
git clone https://github.com/sloancode/atlas.git && bash atlas/scripts/server/setup.sh
```

It takes a few minutes. Near the end it asks for your **Alpaca paper keys**: paste the Key ID,
press Enter, paste the Secret, press Enter (the secret stays invisible while you type). It
checks them with Alpaca (plan only, no orders), saves them only on the server in
`/etc/atlas/atlas.env` (readable by root only), and starts the bot.

## 5. Check it's working

```bash
atlas-bot logs
```

You should see `ATLAS server started`, `news stream connected`, `orders stream connected`, and a
line every minute such as `[schedule] market closed | 3 news scores | ...`. A headline shows up
as `[news AAPL]`. Press **Ctrl+C** to stop watching (the bot keeps running).

You can close the terminal: the bot keeps running, restarts itself if it crashes, and starts
again after a reboot.

## Everyday commands (on the server)

| Command | What it does |
|---|---|
| `atlas-bot logs` | watch live |
| `atlas-bot status` | running? last cycle, code version |
| `atlas-bot stop` / `start` | pause / resume trading (positions and orders stay) |
| `atlas-bot settings` | edit settings; add `ANTHROPIC_API_KEY` here for the AI analyst |
| `atlas-bot keys` | replace the Alpaca keys |
| `atlas-bot update` | pull the newest code from GitHub now |
| `atlas-bot scorecard` | win rate, avg win vs loss, drawdown, vs holding SPY |
| `atlas-bot predict` | prediction markets: what Alpaca sends back, the strategy's money and results |
| `atlas-bot reports` | daily full reports (JSON lines, 14 days kept) |
| `atlas-bot vault` | connect the bot to your Obsidian vault, one time ([OBSIDIAN.md](OBSIDIAN.md)) |

Settings you can change (in `atlas-bot settings`) are listed in
`scripts/server/atlas.env.example`: cycle interval, which streams, data feed, drawdown reset
date, RSS feeds, SEC user agent, the AI analyst key and its monthly cap.

## Good to know

- **Rate limits.** A cycle makes about 15 to 30 Alpaca calls; with a 60 s interval and at most
  one cycle every 30 s on busy news, that stays well under Alpaca's 200 calls a minute. The free
  plan allows one live data stream connection at a time, so don't run a second copy elsewhere.
- **Oracle "idle" rule.** Oracle can reclaim Always Free machines that stay almost idle for a
  week. If you ever get that email, upgrade the account to **Pay As You Go**: Always Free
  resources stay free, and the machine is no longer reclaimed.
- **The website/database aren't needed** on the server; it runs only the bot.
- **Scorecard**: the GitHub Actions run used to show it; on the server type `atlas-bot scorecard`.
