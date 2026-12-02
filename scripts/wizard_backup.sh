#!/usr/bin/env bash
# Owner wizard for the off-host backup (GUIDE section 8, Backups): the R2 bucket
# rotaria-backups in APAC with its lifecycle rules, an R2 token limited to that
# bucket, the age key pair, then a write/read probe, the token isolation check,
# and an optional local backup and restore drill.
#
#   scripts/wizard_backup.sh [--dry-run]      (make wizard-backup)
#
# Values land in PROD_ENV (default .env.production, mode 600, never committed).
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE=${PROD_ENV:-.env.production}
# shellcheck source=scripts/wizard_lib.sh
source scripts/wizard_lib.sh

BUCKET=rotaria-backups
APP_BUCKET=baca-epubs
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

copy_to_clipboard() {
  if command -v wl-copy >/dev/null 2>&1; then wl-copy
  elif command -v xclip >/dev/null 2>&1; then xclip -selection clipboard
  elif command -v pbcopy >/dev/null 2>&1; then pbcopy
  else return 1; fi
}

# expect_code GOT WANT LABEL: one probe line; a mismatch sets bad=1.
expect_code() {
  if [[ $1 == "$2" ]]; then ok "$3: $1"; else fail "$3: $1, expected $2"; bad=1; fi
}

clear_clipboard() {
  if command -v wl-copy >/dev/null 2>&1; then wl-copy --clear
  elif command -v xclip >/dev/null 2>&1; then printf '' | xclip -selection clipboard
  elif command -v pbcopy >/dev/null 2>&1; then printf '' | pbcopy
  fi 2>/dev/null || true
}

TOTAL_STAGES=7
banner "Off-host backup: R2 bucket, token, and age key"
prepare_env_file

stage "R2 bucket $BUCKET in APAC"
say "Backups need their own bucket, placed in Asia-Pacific like baca-epubs."
if dry; then
  note "would run: wrangler r2 bucket info $BUCKET (create with --location apac when missing)"
else
  info=$(wrangler r2 bucket info "$BUCKET" 2>&1 || true)
  if ! grep -q '^location:' <<<"$info"; then
    warn "$BUCKET does not exist in the account wrangler is signed in to."
    if confirm "Create $BUCKET now with location hint apac?"; then
      wrangler r2 bucket create "$BUCKET" --location apac
      info=$(wrangler r2 bucket info "$BUCKET" 2>&1 || true)
    fi
  fi
  location=$(awk '/^location:/ { print $2 }' <<<"$info")
  if [[ $location == APAC ]]; then
    ok "$BUCKET exists, location APAC"
  else
    fail "$BUCKET location is '${location:-missing}', expected APAC"
    note "A location hint only counts when a name is first created: delete the empty bucket and create it again."
    exit 1
  fi
fi
pause

stage "Lifecycle rules on $BUCKET"
say "pg/ objects expire after 30 days (env/ copies stay); unfinished uploads abort after 1 day."
if dry; then
  note "would run: wrangler r2 bucket lifecycle list $BUCKET, then add pg-30-hari and multipart-1-hari when missing"
else
  rules=$(wrangler r2 bucket lifecycle list "$BUCKET" 2>&1 || true)
  if ! grep -q 'pg-30-hari' <<<"$rules" && confirm "Add rule pg-30-hari (prefix pg/, expire 30 days)?"; then
    wrangler r2 bucket lifecycle add "$BUCKET" pg-30-hari pg/ --expire-days 30 --force
  fi
  if ! grep -q 'multipart-1-hari' <<<"$rules" && confirm "Add rule multipart-1-hari (whole bucket, abort multipart after 1 day)?"; then
    wrangler r2 bucket lifecycle add "$BUCKET" multipart-1-hari --abort-multipart-days 1 --force
  fi
  rules=$(wrangler r2 bucket lifecycle list "$BUCKET" 2>&1 || true)
  printf '%s\n' "$rules" | sed -n '/pg-30-hari\|multipart-1-hari\|[Pp]refix\|days/p' | sed 's/^/    /'
  if grep -q 'pg-30-hari' <<<"$rules" && grep -q 'multipart-1-hari' <<<"$rules"; then
    ok "both lifecycle rules are on $BUCKET"
  else
    pending "lifecycle rules on $BUCKET (rerun this wizard or add them in R2, $BUCKET, Settings)"
  fi
fi
pause

stage "R2 API token for $BUCKET only"
saved_endpoint=$(_existing BACKUP_S3_ENDPOINT || true)
saved_key=$(_existing BACKUP_S3_ACCESS_KEY_ID || true)
saved_secret=$(_existing BACKUP_S3_SECRET_ACCESS_KEY || true)
if [[ $saved_endpoint =~ ^https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com$ ]] && ! _placeholder "$saved_key" \
  && ! _placeholder "$saved_secret" && confirm "A backup token is saved in $ENV_FILE (key ...${saved_key: -4}). Keep it?"; then
  BACKUP_S3_ENDPOINT=$saved_endpoint BACKUP_S3_ACCESS_KEY_ID=$saved_key BACKUP_S3_SECRET_ACCESS_KEY=$saved_secret
  ok "keeping the saved token"
else
  open_url "https://dash.cloudflare.com/?to=/:account/r2/api-tokens"
  step "Create Account API token; name rotaria-backup."
  step "Permissions: Object Read & Write; Specify bucket(s): $BUCKET only. TTL: forever."
  step "Create, then keep the page open: the Secret Access Key is shown once."
  step "Store all three values in the password manager (entry 'rotaria-backup R2')."
  ask_until R2_ACCOUNT_ID "Account ID (32 hex characters, top right of the R2 overview):" '^[0-9a-f]{32}$'
  ask_until BACKUP_S3_ACCESS_KEY_ID "Access Key ID:" '^[0-9a-f]{32}$' 1
  ask_until BACKUP_S3_SECRET_ACCESS_KEY "Secret Access Key:" '^[0-9a-f]{64}$' 1
  BACKUP_S3_ENDPOINT="https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
  write_env BACKUP_S3_ENDPOINT "$BACKUP_S3_ENDPOINT"
  write_env BACKUP_S3_BUCKET "$BUCKET"
  write_env BACKUP_S3_ACCESS_KEY_ID "$BACKUP_S3_ACCESS_KEY_ID"
  write_env BACKUP_S3_SECRET_ACCESS_KEY "$BACKUP_S3_SECRET_ACCESS_KEY"
fi
pause

stage "Probe: the token writes and reads $BUCKET, and nothing else"
if dry; then
  note "would PUT, GET, and DELETE wizard/probe-<stamp>.txt in $BUCKET, then list $APP_BUCKET with the backup token and $BUCKET with the app token (both must be 403)"
else
  probe="wizard/probe-$(date -u +%Y%m%dT%H%M%SZ).txt"
  printf 'rotaria backup probe\n' > "$WORK/probe"
  bad=0
  code=$(s3_status PUT "$BACKUP_S3_ENDPOINT" "$BUCKET" "$probe" "$BACKUP_S3_ACCESS_KEY_ID" "$BACKUP_S3_SECRET_ACCESS_KEY" "$WORK/probe")
  expect_code "$code" 200 "write $BUCKET/$probe"
  code=$(S3_BODY="$WORK/back" s3_status GET "$BACKUP_S3_ENDPOINT" "$BUCKET" "$probe" "$BACKUP_S3_ACCESS_KEY_ID" "$BACKUP_S3_SECRET_ACCESS_KEY")
  if [[ $code == 200 ]] && cmp -s "$WORK/probe" "$WORK/back"; then ok "read back the same bytes: $code"; else fail "read $BUCKET/$probe: $code"; bad=1; fi
  code=$(s3_status DELETE "$BACKUP_S3_ENDPOINT" "$BUCKET" "$probe" "$BACKUP_S3_ACCESS_KEY_ID" "$BACKUP_S3_SECRET_ACCESS_KEY")
  expect_code "$code" 204 "delete $BUCKET/$probe"
  code=$(s3_status GET "$BACKUP_S3_ENDPOINT" "$APP_BUCKET?list-type=2&max-keys=1" "" "$BACKUP_S3_ACCESS_KEY_ID" "$BACKUP_S3_SECRET_ACCESS_KEY")
  expect_code "$code" 403 "backup token listing $APP_BUCKET"
  app_key=$(_existing S3_ACCESS_KEY_ID || true); app_secret=$(_existing S3_SECRET_ACCESS_KEY || true)
  if _placeholder "$app_key" || _placeholder "$app_secret"; then
    pending "app token isolation check: S3_ACCESS_KEY_ID in $ENV_FILE is still the example; rerun after filling it"
  else
    code=$(s3_status GET "$BACKUP_S3_ENDPOINT" "$BUCKET?list-type=2&max-keys=1" "" "$app_key" "$app_secret")
    expect_code "$code" 403 "app token listing $BUCKET"
  fi
  if (( bad )); then confirm "A check failed. Continue anyway?" || exit 1; fi
fi
pause

stage "age key pair (the private half never reaches a host)"
current=$(_existing BACKUP_AGE_RECIPIENT || true)
if [[ $current =~ ^age1[0-9a-z]{58}$ ]] && ! confirm "BACKUP_AGE_RECIPIENT is already set. Make a new pair? (old dumps still need the old key)"; then
  ok "keeping the saved recipient"
elif ! dry && ! { command -v age >/dev/null && command -v age-keygen >/dev/null; }; then
  fail "age is not installed: paru -S age (macOS: brew install age), then rerun; saved values are kept"
  exit 1
elif dry; then
  note "would run age-keygen into a private temp dir, copy the private key to the clipboard, and test an encrypt/decrypt round trip"
else
  # Classic X25519 keeps the documented age1... form and opens with any age release;
  # age 1.4 makes post-quantum keys by default, and age before 1.3 lacks the flag.
  (umask 077; age-keygen -pq=false -o "$WORK/rotaria-backup.key" 2>/dev/null || age-keygen -o "$WORK/rotaria-backup.key")
  public=$(age-keygen -y "$WORK/rotaria-backup.key")
  [[ $public =~ ^age1[0-9a-z]{58}$ ]] || { fail "age-keygen gave no public key"; exit 1; }
  say "Public key: $public"
  if copy_to_clipboard < "$WORK/rotaria-backup.key"; then
    step "The whole private key file is on the clipboard: paste it into the password manager (entry 'rotaria-backup age')."
  else
    warn "No clipboard tool. The private key file is $WORK/rotaria-backup.key until this stage ends; copy its content from another terminal."
  fi
  step "Also store it on offline media (an encrypted USB stick kept apart from the laptop)."
  until confirm "Saved in the password manager AND on offline media?"; do :; done
  clear_clipboard
  printf 'round trip\n' | age -r "$public" -o "$WORK/rt.age"
  if [[ "$(age -d -i "$WORK/rotaria-backup.key" "$WORK/rt.age")" == 'round trip' ]]; then
    ok "encrypt to the public key and decrypt with the private key: same text"
  else
    fail "round trip failed; nothing written"; exit 1
  fi
  rm -f "$WORK/rotaria-backup.key"
  write_env BACKUP_AGE_RECIPIENT "$public"
fi
pause

stage "Optional: backup and restore drill on the local production stack"
say "Needs the stack from this file running: make prod-build prod-migrate prod-up PROD_ENV=$ENV_FILE"
warn "This file's CLOUDFLARE_TUNNEL_TOKEN must not be the real one (GUIDE section 8)."
if confirm "Run make prod-backup and make prod-restore-drill against $ENV_FILE now?"; then
  make prod-backup PROD_ENV="$ENV_FILE"
  ask_until AGE_SECRET "Paste the AGE-SECRET-KEY-1... line from the password manager:" '^AGE-SECRET-KEY-1[0-9A-Z]{58}$' 1
  (umask 077; printf '%s\n' "$AGE_SECRET" > "$WORK/drill.key")
  unset AGE_SECRET
  make prod-restore-drill AGE_IDENTITY="$WORK/drill.key" PROD_ENV="$ENV_FILE"
  rm -f "$WORK/drill.key"
else
  pending "local drill: make prod-backup prod-restore-drill AGE_IDENTITY=<key file> PROD_ENV=$ENV_FILE"
fi
pause

stage "Production host"
say "Waiting on #255 K1 (one or two hosts) and the first deploy (#54):"
pending "copy the BACKUP_* lines of $ENV_FILE into .env.production on the database host, mode 600"
pending "after the first deploy: objects every 6 hours under $BUCKET/pg/, then sudo make prod-env-copy on the host"
pending "BACKUP_HEARTBEAT_URL comes from scripts/wizard_monitoring.sh"
pause

finish
