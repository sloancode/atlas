#!/usr/bin/env bash
# Run by atlas-update.timer (as root): if GitHub main has new commits, pull them, install any
# new dependencies, refresh the service files and restart the bot. Same code as GitHub Actions
# would run, so merged changes reach the server within about 30 minutes.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OWNER="$(stat -c %U "$ROOT")"
as_owner() { sudo -u "$OWNER" -H "$@"; }
cd "$ROOT"
branch="$(as_owner git rev-parse --abbrev-ref HEAD)"
if [ "$branch" != "main" ]; then
  echo "On branch $branch, not main: not updating."; exit 0
fi
as_owner git fetch -q origin main
if [ "$(as_owner git rev-parse HEAD)" = "$(as_owner git rev-parse origin/main)" ]; then
  exit 0
fi
if ! as_owner git merge -q --ff-only origin/main; then
  echo "Local changes block the update; leaving the code as it is."; exit 0
fi
echo "Updated to $(as_owner git log -1 --format='%h %s')"
UV="$(as_owner bash -lc 'command -v uv || echo ~/.local/bin/uv')"
(cd backend && as_owner "$UV" sync --frozen --no-dev -q)
bash "$ROOT/scripts/server/install-units.sh"
systemctl restart atlas-bot.service
