#!/bin/bash
# Prompts for each secret (hidden input) and writes .env in the current folder,
# which should be the one holding docker-compose.yml.
# Press Enter to keep a value that's already set. Run it again any time to change one.
set -euo pipefail
ENV=.env
touch "$ENV"
chmod 600 "$ENV"

current() { grep -E "^$1=" "$ENV" | head -1 | cut -d= -f2- || true; }

set_var() {
  local tmp
  tmp=$(mktemp)
  grep -vE "^$1=" "$ENV" > "$tmp" || true
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  cat "$tmp" > "$ENV"
  rm -f "$tmp"
}

ask() {  # name, description, hidden(1/0)
  local cur val shown
  cur=$(current "$1")
  if [ -n "$cur" ]; then shown="set, Enter keeps it"; else shown="not set, Enter skips"; fi
  if [ "$3" = 1 ]; then
    read -r -s -p "$1 – $2 [$shown]: " val; echo
  else
    read -r -p "$1 – $2 [${cur:-$shown}]: " val
  fi
  val=$(printf '%s' "$val" | tr -d '\r' | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')  # pasted stray spaces
  if [ -n "$val" ]; then set_var "$1" "$val"; fi
}

if [ -z "$(current API_TOKEN)" ]; then
  set_var API_TOKEN "$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"
  echo "Generated API_TOKEN (see the end for how to show it)."
fi

ask CLAUDE_CODE_OAUTH_TOKEN "from 'claude setup-token'" 1
ask GITHUB_TOKEN "fine-grained, read-only" 1
ask ASANA_TOKEN "personal access token (optional)" 1
ask MS_CLIENT_ID "Entra app (client) ID" 0
ask MS_TENANT "common, consumers, organizations or tenant id" 0
[ -n "$(current MS_TENANT)" ] || set_var MS_TENANT common
ask DISCORD_WEBHOOK_URL "channel webhook for the auction house report (optional)" 1
ask NTFY_TOKEN "only for a protected ntfy topic (optional)" 1

echo
echo "Saved $(pwd)/$ENV with these keys set:"
grep -E '^[A-Z_]+=.+' "$ENV" | cut -d= -f1 | sed 's/^/  /'
echo
echo "Show your API_TOKEN for the phone:  grep API_TOKEN $(pwd)/$ENV"
