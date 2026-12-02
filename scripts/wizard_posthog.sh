#!/usr/bin/env bash
# Owner wizard for error tracking (GUIDE section 3, POSTHOG_API_KEY): PostHog
# Error Tracking in the EU region, the project token server and worker share,
# a spend limit, one test exception sent straight to the capture API, and an
# optional forced 500 on the local production stack.
#
#   scripts/wizard_posthog.sh [--dry-run]      (make wizard-posthog)
#
# POSTHOG_API_KEY and POSTHOG_HOST land in PROD_ENV (default .env.production,
# mode 600, never committed).
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE=${PROD_ENV:-.env.production}
# shellcheck source=scripts/wizard_lib.sh
source scripts/wizard_lib.sh

EU_APP=https://eu.posthog.com
EU_HOST=https://eu.i.posthog.com
KEY_RE='^phc_[A-Za-z0-9]{20,}$'

# send_test_exception KEY: posts one personless $exception to the EU capture
# API; prints the HTTP status. The key travels in a body file, never in argv.
send_test_exception() {
  local id; id=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
  KEY="$1" ID="wizard-$id" jq -n '{
      api_key: env.KEY, event: "$exception", distinct_id: env.ID,
      properties: {
        "$process_person_profile": false,
        "$exception_list": [{type: "WizardTest", value: "rotaria wizard test exception",
                             mechanism: {handled: true, synthetic: false}}],
        release: "wizard", environment: "wizard"
      }
    }' > "$WORK/event.json"
  curl -s -o /dev/null -w '%{http_code}' --max-time 20 \
    -H 'Content-Type: application/json' --data-binary @"$WORK/event.json" \
    "$EU_HOST/i/v0/e/" || true
}

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

TOTAL_STAGES=6
banner "PostHog Error Tracking (EU region) for server and worker"
prepare_env_file

stage "Project in the EU region"
open_url "$EU_APP"
step "Sign in at eu.posthog.com (the same account posthog-cli is logged in to). New account: sign up there, region EU."
step "Use the project analytics will use (ADR-42), or create one: name rotaria."
warn "The region cannot change later; a project made at us.posthog.com means a new project at eu.posthog.com."
pause "The address bar shows eu.posthog.com? Press Enter"

stage "Project token"
step "Settings > Project > General: copy the Project token (phc_...) into the password manager (entry 'rotaria PostHog token')."
note "The project token only sends events; never paste a personal API key (phx_...), which the server refuses."
ask_until POSTHOG_API_KEY "Project token (phc_...):" "$KEY_RE" 1
write_env POSTHOG_API_KEY "$POSTHOG_API_KEY"
write_env POSTHOG_HOST "$EU_HOST"
pause

stage "Privacy and spend"
step "Settings > Project: turn on discarding client IP data (the server sends no IP of a reader, this keeps it so)."
step "Billing: the plan reads free (100,000 exceptions a month); set the Error tracking billing limit so nothing is charged."
step "Take a screenshot of the billing limit for issue #58."
pause "IP data discarded and billing limit set? Press Enter"

stage "Test exception to the capture API"
if dry; then
  note "would POST one personless \$exception 'rotaria wizard test exception' (environment wizard) to $EU_HOST"
else
  code=$(send_test_exception "$POSTHOG_API_KEY")
  if [[ $code == 200 ]]; then
    ok "PostHog accepted the test exception: $code"
    open_url "$EU_APP/error_tracking"
    step "Error tracking: 'WizardTest: rotaria wizard test exception' appears within a few minutes; resolve it."
    pause "Seen? Press Enter"
  else
    fail "PostHog answered $code; check the token, then rerun"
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
  step "Error tracking: the newest exception has properties request_id, path without a query,"
  step "release server@<version> and environment production, no person, and no email or token anywhere."
  pause "Exception checked? Press Enter"
else
  pending "forced 500 on the local stack (issue #58 L5)"
fi
pause

stage "Production hosts"
pending "POSTHOG_API_KEY and POSTHOG_HOST in .env.production of the host that runs the server and the worker"
pending "after the first deploy: a failed ingestion (an EPUB without META-INF/container.xml) shows job_id and release worker@<version>"
pause

finish
