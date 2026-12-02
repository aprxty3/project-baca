#!/usr/bin/env bash
# Owner wizard for error tracking (GUIDE section 3, SENTRY_DSN): a Sentry
# organization in the EU region on the free Developer plan, the project and its
# DSN, spike protection, a test event sent straight to the DSN, and an optional
# forced 500 on the local production stack.
#
#   scripts/wizard_sentry.sh [--dry-run]      (make wizard-sentry)
#
# SENTRY_DSN lands in PROD_ENV (default .env.production, mode 600, never committed).
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE=${PROD_ENV:-.env.production}
# shellcheck source=scripts/wizard_lib.sh
source scripts/wizard_lib.sh

DSN_RE='^https://([0-9a-f]{32})@([a-z0-9.-]+)/([0-9]+)$'

# send_test_event DSN: posts one info event to the DSN's envelope endpoint; prints the HTTP status.
send_test_event() {
  [[ $1 =~ $DSN_RE ]] || return 1
  local key=${BASH_REMATCH[1]} host=${BASH_REMATCH[2]} project=${BASH_REMATCH[3]} id now
  id=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
  now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  printf '{"event_id":"%s","sent_at":"%s"}\n{"type":"event"}\n{"event_id":"%s","timestamp":"%s","level":"info","platform":"other","environment":"wizard","release":"wizard","message":"rotaria wizard test event"}\n' \
    "$id" "$now" "$id" "$now" > "$WORK/envelope"
  printf 'header = %s\n' "$(cfg_quote "X-Sentry-Auth: Sentry sentry_version=7, sentry_client=rotaria-wizard/1, sentry_key=$key")" \
    | curl -K - -s -o /dev/null -w '%{http_code}' --max-time 20 \
        -H 'Content-Type: application/x-sentry-envelope' --data-binary @"$WORK/envelope" \
        "https://$host/api/$project/envelope/" || true
}

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

TOTAL_STAGES=6
banner "Sentry (EU region) for server and worker"
prepare_env_file

stage "Organization in the EU region"
open_url "https://sentry.io/signup/"
step "New account: sign up. Existing account: Create a New Organization."
step "Organization name, e.g. rotaria. Data Storage Location: EU (Frankfurt). Plan: Developer (free)."
warn "The region cannot change later; an org made in the US means a new org in the EU."
pause "Organization settings show the EU data location? Press Enter"

stage "Project and DSN"
step "Projects > Create Project: platform Rust, name rotaria, default team; Create Project."
step "Skip the SDK guide: the code is already on develop (server and worker share one DSN)."
step "Project > Settings > SDK Setup > Client Keys (DSN): copy the DSN into the password manager (entry 'rotaria Sentry DSN')."
ask_until SENTRY_DSN "DSN (https://<key>@<host>/<project-id>):" "$DSN_RE" 1
if ! dry && [[ $SENTRY_DSN =~ $DSN_RE ]] && [[ ${BASH_REMATCH[2]} != *.de.sentry.io ]]; then
  warn "The DSN host ${BASH_REMATCH[2]} is not *.de.sentry.io: check the organization's data location."
fi
write_env SENTRY_DSN "$SENTRY_DSN"
pause

stage "Spike protection and spend"
step "Settings > Spike Protection: turn it on for rotaria (or Enable All)."
step "Settings > Subscription: the plan reads Developer; take a screenshot for the issue."
note "The Developer plan has no pay-as-you-go, so the spend ceiling is 0 without another setting."
pause "Spike protection on and plan Developer? Press Enter"

stage "Test event to the DSN"
if dry; then
  note "would POST one info event 'rotaria wizard test event' (environment wizard) to the DSN's envelope endpoint"
else
  code=$(send_test_event "$SENTRY_DSN")
  if [[ $code == 200 ]]; then
    ok "Sentry accepted the test event: $code"
    step "Sentry > Issues (environment wizard): 'rotaria wizard test event' appears within a minute; resolve it."
    pause "Seen? Press Enter"
  else
    fail "Sentry answered $code; check the DSN, then rerun"
    exit 1
  fi
fi
pause

stage "Optional: forced 500 on the local production stack"
say "Needs the stack from $ENV_FILE running: make prod-build prod-migrate prod-up PROD_ENV=$ENV_FILE"
say "Postgres stops for a moment, so the server answers 500 and reports it."
if confirm "Run the forced 500 now?"; then
  compose=(docker compose --env-file "$ENV_FILE" -f docker-compose.prod.yml)
  project=$("${compose[@]}" config --format json | jq -r .name)
  "${compose[@]}" stop postgres
  docker run --rm --network "${project}_tunnel" busybox wget -S -O- \
    'http://edge/api/v1/books/00000000-0000-0000-0000-000000000000?email=uji%40example.com' 2>&1 | head -5 || true
  "${compose[@]}" start postgres
  step "Sentry > Issues: the newest event has tag request_id, release server@<version>, environment production,"
  step "and no Authorization, cookie, email= query, body, or email or token in its breadcrumbs."
  pause "Event checked? Press Enter"
else
  pending "forced 500 on the local stack (issue #58 L5)"
fi
pause

stage "Production hosts"
pending "SENTRY_DSN in .env.production of every host that runs the server or the worker (#255 K1: one or two hosts)"
pending "after the first deploy: a failed ingestion (an EPUB without META-INF/container.xml) shows job_id and release worker@<version>"
pause

finish
