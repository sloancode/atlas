#!/usr/bin/env bash
# One-time: connect the bot to your private Obsidian vault repo (see docs/OBSIDIAN.md).
# Run on the server as your normal user:   atlas-bot vault
# Safe to re-run. It makes a key that can only reach the vault repo, never your other repos.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE=/etc/atlas/atlas.env
KEY="$HOME/.ssh/atlas_vault"
DIR="$HOME/atlas-vault"
step() { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }
ok() { printf '\033[1;32m%s\033[0m\n' "$*"; }

if [ "$(id -u)" -eq 0 ]; then echo "Run this as your normal user (for example 'ubuntu'), not root."; exit 1; fi
OWNER="$(git -C "$ROOT" remote get-url origin | sed -E 's#.*github.com[:/]([^/]+)/.*#\1#')"
REPO="${1:-$OWNER/atlas-vault}"
SSH="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"

if [ ! -f "$KEY" ]; then
  step "Making a key for the vault"
  mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
  ssh-keygen -q -t ed25519 -N "" -C "atlas-bot vault" -f "$KEY"
fi

if ! GIT_SSH_COMMAND="$SSH" git ls-remote "git@github.com:$REPO.git" >/dev/null 2>&1; then
  step "Give this key to GitHub (one time)"
  echo "1. Open:  https://github.com/$REPO/settings/keys/new"
  echo "2. Title: Oracle bot"
  echo "3. Key:   copy the whole line below and paste it in"
  echo
  cat "$KEY.pub"
  echo
  echo "4. Tick 'Allow write access', then click 'Add key'."
  read -rp "Press Enter when that's done... " _
  if ! GIT_SSH_COMMAND="$SSH" git ls-remote "git@github.com:$REPO.git" >/dev/null 2>&1; then
    echo "GitHub still says no. Check the key was added to $REPO, then run:  atlas-bot vault"
    exit 1
  fi
fi
ok "GitHub accepts the key."

if [ ! -d "$DIR/.git" ]; then
  step "Downloading the vault to $DIR"
  GIT_SSH_COMMAND="$SSH" git clone -q "git@github.com:$REPO.git" "$DIR"
fi
git -C "$DIR" config core.sshCommand "$SSH"
git -C "$DIR" config user.name "Atlas bot"
git -C "$DIR" config user.email "atlas-bot@users.noreply.github.com"
git -C "$DIR" config pull.rebase true
if ! git -C "$DIR" push -q --dry-run origin HEAD >/dev/null 2>&1; then
  echo "The key can read but not write. On GitHub, edit the key and tick 'Allow write access'."
  exit 1
fi
ok "The bot can write to the vault."

step "Turning it on"
tmp="$(mktemp)"; chmod 600 "$tmp"
sudo cat "$ENV_FILE" | grep -v '^ATLAS_VAULT_DIR=' > "$tmp" || true
echo "ATLAS_VAULT_DIR=$DIR" >> "$tmp"
sudo install -m 600 -o root -g root "$tmp" "$ENV_FILE"; rm -f "$tmp"
sudo systemctl restart atlas-bot.service
ok "
Done. The bot now writes Status.md and Journal/ notes and pushes them about every 15 minutes.
It reads 'Bot rules.md' from the vault every cycle. Check with:  atlas-bot logs"
