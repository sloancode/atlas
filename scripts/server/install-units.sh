#!/usr/bin/env bash
# Writes the systemd units and the atlas-bot helper command (run as root; used by setup/update).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OWNER="$(stat -c %U "$ROOT")"
HOME_DIR="$(getent passwd "$OWNER" | cut -d: -f6)"
for unit in atlas-bot.service atlas-update.service atlas-update.timer \
  atlas-brain.service atlas-brain.timer; do
  sed -e "s|@USER@|$OWNER|g" -e "s|@ROOT@|$ROOT|g" -e "s|@HOME@|$HOME_DIR|g" \
    "$ROOT/scripts/server/$unit" > "/etc/systemd/system/$unit"
done
chmod +x "$ROOT/scripts/server/"*.sh "$ROOT/scripts/server/atlas-bot"
ln -sf "$ROOT/scripts/server/atlas-bot" /usr/local/bin/atlas-bot
systemctl daemon-reload
