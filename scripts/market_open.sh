#!/bin/bash
# One open-mail attempt, as launchd runs it every 10 minutes.
#
# `ftrade market-mail --session open` exits at once outside 09:35-10:30 New
# York time without touching OpenD, so running it all day is cheap and needs
# no daylight-saving calendar. It runs under launchd (the login session) so
# the SMTP password in the login Keychain is readable.
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FTRADE="$REPO_DIR/.venv/bin/ftrade"
cd "$REPO_DIR" || exit 1

# OpenD down: say so once from 10:00 New York (the command checks the window
# and the once-a-day rule), rather than staying silent.
if ! /usr/bin/nc -z -G 2 127.0.0.1 11111 2>/dev/null; then
  exec "$FTRADE" market-mail --session open --opend-down
fi

# A hung futu connect would block every later slot; cap the run at 5 minutes.
exec /usr/bin/perl -e 'alarm shift; exec @ARGV' 300 "$FTRADE" market-mail --session open
