#!/usr/bin/env bash
# One-time setup of the always-on ATLAS paper bot on a fresh Ubuntu server (for example an
# Oracle Cloud "Always Free" machine). See docs/SERVER.md. Safe to re-run.
#
#   git clone https://github.com/sloancode/atlas.git && bash atlas/scripts/server/setup.sh
#
# It asks for your Alpaca PAPER keys (typing is hidden) and stores them only on this server,
# in /etc/atlas/atlas.env, readable by root only. It never prints them.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE=/etc/atlas/atlas.env
step() { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }
ok() { printf '\033[1;32m%s\033[0m\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user (for example 'ubuntu'), not as root."; exit 1
fi

step "Installing system packages"
sudo apt-get update -qq
sudo apt-get install -y -qq curl ca-certificates git >/dev/null

# Small free machines have 1 GB of memory; a swap file stops installs from running out.
mem_kb="$(awk '/MemTotal/ {print $2}' /proc/meminfo)"
if [ "$mem_kb" -lt 2000000 ] && ! swapon --show | grep -q .; then
  step "Adding a 2 GB swap file (this machine has little memory)"
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

step "Installing uv (it also brings Python 3.13)"
if ! command -v uv >/dev/null && [ ! -x "$HOME/.local/bin/uv" ]; then
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
fi
UV="$(command -v uv || echo "$HOME/.local/bin/uv")"

step "Installing the bot's Python packages"
(cd "$ROOT/backend" && "$UV" sync --frozen --no-dev -q)

if ! sudo test -s "$ENV_FILE" || [ "${1:-}" = "--keys" ]; then
  step "Your Alpaca PAPER keys (from app.alpaca.markets, Paper account -> API Keys)"
  echo "Paste each one and press Enter. The secret won't show while you type; that's normal."
  read -rp  "  API Key ID:     " KEY_ID
  read -rsp "  API Secret Key: " SECRET; echo
  KEY_ID="$(echo "$KEY_ID" | tr -d '[:space:]')"; SECRET="$(echo "$SECRET" | tr -d '[:space:]')"
  if [ -z "$KEY_ID" ] || [ -z "$SECRET" ]; then echo "Both keys are needed."; exit 1; fi

  step "Checking the keys with Alpaca (paper account, plan only, no orders)"
  if ! (cd "$ROOT/backend" && ALPACA_API_KEY_ID="$KEY_ID" ALPACA_API_SECRET_KEY="$SECRET" \
      .venv/bin/python -m app.services.trading.server --paper --once --dry-run >/tmp/atlas-check.json 2>&1); then
    echo "That didn't work. What Alpaca said:"
    grep -m1 '"error"' /tmp/atlas-check.json || tail -5 /tmp/atlas-check.json
    rm -f /tmp/atlas-check.json
    echo "Check the keys are the PAPER ones and run:  bash $ROOT/scripts/server/setup.sh --keys"
    exit 1
  fi
  rm -f /tmp/atlas-check.json
  ok "Keys work."

  sudo mkdir -p /etc/atlas && sudo chmod 700 /etc/atlas
  tmp="$(mktemp)"; chmod 600 "$tmp"
  if sudo test -s "$ENV_FILE"; then sudo cat "$ENV_FILE" > "$tmp"; else cp "$ROOT/scripts/server/atlas.env.example" "$tmp"; fi
  grep -v -e '^ALPACA_API_KEY_ID=' -e '^ALPACA_API_SECRET_KEY=' "$tmp" > "$tmp.new" || true
  { echo "ALPACA_API_KEY_ID=$KEY_ID"; echo "ALPACA_API_SECRET_KEY=$SECRET"; cat "$tmp.new"; } > "$tmp"
  sudo install -m 600 -o root -g root "$tmp" "$ENV_FILE"
  rm -f "$tmp" "$tmp.new"; unset KEY_ID SECRET
fi

step "Installing the always-on service"
sudo bash "$ROOT/scripts/server/install-units.sh"
sudo systemctl enable -q atlas-bot.service atlas-update.timer
sudo systemctl restart atlas-bot.service
sudo systemctl start atlas-update.timer

sleep 8
if systemctl is-active -q atlas-bot.service; then
  ok "
The bot is running and will keep running (it restarts by itself and after reboots).
It updates itself from GitHub main every 30 minutes.

  atlas-bot logs      watch what it does (Ctrl+C to stop watching)
  atlas-bot status    is it running? last cycle
  atlas-bot stop      pause trading      atlas-bot start   resume
  atlas-bot help      everything else"
else
  echo "The service didn't start. Recent log:"; sudo journalctl -u atlas-bot -n 30 --no-pager
  exit 1
fi
