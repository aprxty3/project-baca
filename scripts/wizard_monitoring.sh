#!/usr/bin/env bash
# Owner wizard for monitoring and alerts (GUIDE section 8, Monitoring): the
# Telegram alert channel, Healthchecks.io dead-man checks for backups and the
# worker, the Uptime Kuma monitor, Beszel alerts, and the alert drills.
#
#   scripts/wizard_monitoring.sh [--dry-run]      (make wizard-monitoring)
#
# The ping URLs land in PROD_ENV (default .env.production) as
# BACKUP_HEARTBEAT_URL and WORKER_HEARTBEAT_URL; the bot token, chat id, and a
# read-only Healthchecks.io API key land in MONITORING_ENV (default
# .env.monitoring). Both stay mode 600 and are never committed. The wizard never
# pings a check: the first ping starts its period, and only production may do that.
set -euo pipefail
cd "$(dirname "$0")/.."
PROD_FILE=${PROD_ENV:-.env.production}
MON_FILE=${MONITORING_ENV:-.env.monitoring}
ENV_FILE=$MON_FILE
# shellcheck source=scripts/wizard_lib.sh
source scripts/wizard_lib.sh

HC_URL_RE='^https://hc-ping\.com/[A-Za-z0-9_-]+(/[a-z0-9_-]+)?$'

# telegram METHOD [name=value ...]: one Bot API call; the token reaches curl on stdin.
telegram() {
  local method=$1; shift
  {
    printf 'url = %s\n' "$(cfg_quote "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/$method")"
    local kv; for kv in "$@"; do printf 'data-urlencode = %s\n' "$(cfg_quote "$kv")"; done
  } | curl -K - -s --max-time 20 || true
}

# hc_check NAME TIMEOUT GRACE: the check exists with that period and grace (seconds).
hc_check() {
  local row
  row=$(jq -c --arg n "$1" '.checks[]? | select(.name == $n) | {timeout, grace, status}' <<<"$HC_CHECKS" | head -n1)
  if [[ -z $row ]]; then fail "no check named $1"; return 1; fi
  if [[ $(jq -r '"\(.timeout) \(.grace)"' <<<"$row") == "$2 $3" ]]; then
    ok "$1: period $(( $2 / 60 )) min, grace $(( $3 / 60 )) min, status $(jq -r .status <<<"$row")"
  else
    fail "$1 is $row, expected timeout $2 and grace $3"; return 1
  fi
}

TOTAL_STAGES=7
banner "Monitoring: alert channel, dead-man checks, uptime, disk"

stage "Decision: the uptime tool"
say "Recommended: Uptime Kuma on VPS-1 beside the Beszel hub (per-minute checks, certificate alerts, free)."
say "It stays valid while the worker dead-man check (rotaria-worker) watches VPS-1 from outside."
note "Whether VPS-1 stays in production waits on #255 K1; the Uptime Kuma stage below waits with it."
if confirm "Post 'Alat uptime: Uptime Kuma di VPS-1' on issue #115 with gh?"; then
  ask REASON "One-sentence reason:"
  gh issue comment 115 --body "Alat uptime: Uptime Kuma di VPS-1. $REASON"
else
  pending "record the uptime tool on issue #115"
fi
pause

stage "Alert channel: Telegram bot"
open_url "https://t.me/BotFather"
step "Send /newbot to @BotFather, pick a name and a username ending in bot; copy the token it sends."
step "Store the token in the password manager (entry 'rotaria alert bot')."
ask_until TELEGRAM_BOT_TOKEN "Bot token:" '^[0-9]+:[A-Za-z0-9_-]{30,}$' 1
step "Open the new bot in Telegram and send it any message."
pause "Sent? Press Enter"
if dry; then
  TELEGRAM_CHAT_ID=dry-run-chat
  note "would read the chat id from getUpdates and send a test message"
else
  TELEGRAM_CHAT_ID=$(_existing TELEGRAM_CHAT_ID || true)
  until [[ $TELEGRAM_CHAT_ID =~ ^-?[0-9]+$ ]]; do
    TELEGRAM_CHAT_ID=$(telegram getUpdates | jq -r '[.result[]? | (.message // .channel_post).chat.id] | last // empty')
    [[ $TELEGRAM_CHAT_ID =~ ^-?[0-9]+$ ]] || pause "No message seen yet; send the bot another message, then press Enter"
  done
  if [[ $(telegram sendMessage "chat_id=$TELEGRAM_CHAT_ID" "text=Rotaria alert channel test" | jq -r .ok) == true ]]; then
    ok "test message sent; it should be on your phone now"
  else
    fail "sendMessage failed; check the token"; exit 1
  fi
fi
write_env TELEGRAM_BOT_TOKEN "$TELEGRAM_BOT_TOKEN"
write_env TELEGRAM_CHAT_ID "$TELEGRAM_CHAT_ID"
step "Store the chat id with the bot token in the password manager."
pause

stage "Healthchecks.io: account, Telegram, check rotaria-backup"
open_url "https://healthchecks.io/accounts/signup/"
step "Sign up with the owner's email (an email integration is made for it)."
step "Integrations > Telegram > Add Integration; follow the page (it messages @HealthchecksBot), then press Test!"
step "Checks > Add Check: Name rotaria-backup, Slug rotaria-backup, Schedule Simple, Period 6 hours, Grace Time 1 hour; Save."
step "On the check, Notification Methods: Telegram and email on. Delete 'My First Check'."
step "Copy the ping URL from How To Ping into the password manager. Do not open it: a ping starts the period."
ENV_FILE=$PROD_FILE ask_until BACKUP_HEARTBEAT_URL "Ping URL of rotaria-backup:" "$HC_URL_RE" 1
ENV_FILE=$PROD_FILE prepare_env_file
ENV_FILE=$PROD_FILE write_env BACKUP_HEARTBEAT_URL "$BACKUP_HEARTBEAT_URL"
pause

stage "Healthchecks.io: check rotaria-worker"
step "Add Check: Name rotaria-worker, Slug rotaria-worker, Schedule Simple, Period 10 minutes, Grace Time 10 minutes; Save."
step "Notification Methods: Telegram and email on. Copy its ping URL; do not open it."
ENV_FILE=$PROD_FILE ask_until WORKER_HEARTBEAT_URL "Ping URL of rotaria-worker:" "$HC_URL_RE" 1
[[ $WORKER_HEARTBEAT_URL != "$BACKUP_HEARTBEAT_URL" ]] || { fail "that is the backup check's URL"; exit 1; }
ENV_FILE=$PROD_FILE write_env WORKER_HEARTBEAT_URL "$WORKER_HEARTBEAT_URL"
note "The worker reads it on the host that runs the worker (#255 K1)."
pause

stage "Verify both checks through a read-only API key"
step "Project Settings > API Access > Create API key (read-only); copy the read-only key."
ask_until HEALTHCHECKS_READ_KEY "Read-only API key:" '^[A-Za-z0-9_-]{20,}$' 1
write_env HEALTHCHECKS_READ_KEY "$HEALTHCHECKS_READ_KEY"
if dry; then
  note "would list checks and expect rotaria-backup 21600/3600 s and rotaria-worker 600/600 s"
else
  HC_CHECKS=$(printf 'header = %s\n' "$(cfg_quote "X-Api-Key: $HEALTHCHECKS_READ_KEY")" \
    | curl -K - -s --max-time 20 https://healthchecks.io/api/v3/checks/ || true)
  bad=0
  hc_check rotaria-backup 21600 3600 || bad=1
  hc_check rotaria-worker 600 600 || bad=1
  (( bad )) && pending "fix the Healthchecks.io check settings above and rerun"
fi
pause

stage "Uptime Kuma on VPS-1 (waits on #255 K1)"
say "Run these yourself on VPS-1 once K1 keeps VPS-1 (the wizard never connects to a host):"
note "  sudo docker run -d --restart=always -p 127.0.0.1:3001:3001 -v uptime-kuma:/app/data --name uptime-kuma louislam/uptime-kuma:2"
note "  from the laptop: ssh -L 3001:127.0.0.1:3001 <admin>@<VPS-1>, then open http://localhost:3001"
say "Then in Uptime Kuma:"
note "  Settings > Notifications > Set Up Notification: Telegram, the bot token and chat id from $MON_FILE, Default enabled, Test, Save"
note "  Settings > Notifications > TLS Certificate Expiry: the list holds 14"
note "  Add New Monitor: HTTP(s), rotaria-api, https://rotaria.site/api/v1/health, interval 60, retries 2,"
note "  Certificate Expiry Notification on; Pause it until the first deploy (the site answers 530)"
pending "Uptime Kuma on VPS-1 and the rotaria-api monitor (#255 K1)"
pause

stage "Beszel alerts and the drills"
say "Beszel hub on VPS-1: Settings > Notifications > Add URL telegram://<bot-token>@telegram?chats=<chat-id>, Save, send a test."
say "Bell icon per system: Disk Usage above 80 percent for 10 minutes, Memory Usage 90 percent for 10 minutes, Status on."
pending "Beszel alerts for VPS-2, and for VPS-1 once its agent runs (#255 K1)"
pending "after the first deploy (manual QA E8): stop Redis, a 1-minute rotaria-backup period, a 1 percent disk alert, a 100-day certificate warning, a stopped worker; note start and alert times"
pause

finish
