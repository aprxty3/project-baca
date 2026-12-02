#!/usr/bin/env bash
# Owner wizard for Cloudflare Access in front of rotaria.site (GUIDE section 8,
# Cloudflare Access): One-time PIN login, the service token rotaria-app, the
# applications rotaria and rotaria-health, then checks from outside that the
# gate holds before cloudflared first runs.
#
#   scripts/wizard_access.sh [--dry-run]      (make wizard-access)
#
# The service token lands in ACCESS_ENV (default .env.access, mode 600, never
# committed) as CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET, the names
# make deploy-probe and make prod-smoke read: set -a; . ./.env.access; set +a.
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE=${ACCESS_ENV:-.env.access}
# shellcheck source=scripts/wizard_lib.sh
source scripts/wizard_lib.sh

SITE=https://rotaria.site
ZT=https://one.dash.cloudflare.com/

# status URL [token]: "<code> <redirect>" of one GET, with the service token when asked.
status() {
  {
    if [[ ${2:-} == token ]]; then
      printf 'header = %s\n' "$(cfg_quote "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID")"
      printf 'header = %s\n' "$(cfg_quote "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET")"
    fi
  } | curl -K - -s -o /dev/null --max-time 20 -w '%{http_code} %{redirect_url}' "$1" || true
}

# expect_gate URL: Access answers (302 to the login, or 403) before the origin.
expect_gate() {
  local got; got=$(status "$1")
  if [[ $got == 302\ *cloudflareaccess.com* || $got == 403\ * ]]; then ok "gated: $1 -> ${got%% *}"
  else fail "not gated: $1 -> $got"; BAD=1; fi
}

# expect_through URL [token]: Access lets it pass (the origin answers, 530 until it runs).
expect_through() {
  local got; got=$(status "$1" "${2:-}")
  if [[ $got != 302\ * && $got != 403\ * && $got != 000\ * ]]; then ok "passes Access: $1 -> ${got%% *}"
  else fail "held by Access: $1 -> $got"; BAD=1; fi
}

TOTAL_STAGES=7
banner "Cloudflare Access in front of rotaria.site"

stage "Decision K-R1: covers through the bypass?"
say "<img> in the tester app sends no Access header, so covers fail behind Access."
say "  a) bypass rotaria.site/api/v1/covers/ (public-domain covers, no user data; recommended)"
say "  b) no bypass; the tester app shows no covers until the public opening"
COVERS=""
until [[ $COVERS == a || $COVERS == b ]]; do
  ask COVERS "Your choice (a or b):"
  dry && COVERS=a
done
if confirm "Post 'K-R1: $COVERS' as a comment on issue #171 with gh?"; then
  ask REASON "One-sentence reason:"
  gh issue comment 171 --body "K-R1: $COVERS. $REASON"
else
  pending "record K-R1: $COVERS on issue #171"
fi
pause

stage "Zero Trust and One-time PIN login"
open_url "$ZT"
step "Zero Trust opens (the team exists: Tunnel rotaria-vps2 was made there). New account: Free plan."
step "Integrations > Identity providers > Add new identity provider > One-time PIN > Save."
step "Already listed: nothing to do."
pause "One-time PIN is listed under Your identity providers? Press Enter"

stage "Service token rotaria-app"
open_url "$ZT"
step "Access controls > Service credentials > Service Tokens > Create Service Token."
step "Name rotaria-app; Service Token Duration 1 year; Generate token."
step "Copy Client ID and Client Secret into the password manager (entry 'rotaria-app Access'): the secret is shown once."
ask_until CF_ACCESS_CLIENT_ID "Client ID (ends in .access):" '^[0-9a-f]+\.access$' 1
# Newer tokens carry a cfast_ prefix; older ones are 64 hex characters.
ask_until CF_ACCESS_CLIENT_SECRET "Client Secret (cfast_... or 64 hex):" '^(cfast_[A-Za-z0-9_-]{32,}|[0-9a-f]{64})$' 1
write_env CF_ACCESS_CLIENT_ID "$CF_ACCESS_CLIENT_ID"
write_env CF_ACCESS_CLIENT_SECRET "$CF_ACCESS_CLIENT_SECRET"
dry || chmod 600 "$ENV_FILE"
pending "GitHub environment production secrets CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET (made with the environment in #54)"
pause

stage "Application rotaria (the whole site)"
open_url "$ZT"
step "Access controls > Applications > Create new application > Self-hosted and private."
step "Add public hostname: domain rotaria.site, subdomain and path empty; add a second: subdomain www, domain rotaria.site."
step "Application name rotaria."
step "Policy 'penguji': Action Allow, Include Emails = the owner and adult testers."
step "Policy 'app-token': Action Service Auth, Include Service Token = rotaria-app."
step "Login methods: One-time PIN only. Session Duration: 1 month. Create."
step "Edit rotaria > Advanced settings > CORS settings > turn on 'Bypass options requests to origin' > Save."
pause "rotaria shows two hostnames, two policies, and the OPTIONS bypass? Press Enter"

stage "Application rotaria-health (bypass)"
open_url "$ZT"
step "Create new application > Self-hosted and private > Add public hostname: domain rotaria.site, path api/v1/health."
[[ $COVERS == a ]] && step "Add a second public hostname: domain rotaria.site, path api/v1/covers/."
step "Name rotaria-health; policy 'publik': Action Bypass, Include Everyone; Create."
note "Cannot find the Path field? Stop here and send a screenshot of the form before saving."
pause "rotaria-health saved? Press Enter"

stage "Checks from outside (before cloudflared runs)"
if dry; then
  note "would expect 302 to cloudflareaccess.com or 403 on $SITE/, /read/<uuid>, /api/v1/books without a token,"
  note "and no Access answer on /api/v1/health, /api/v1/books with the token, and the covers path when K-R1 is a"
else
  BAD=0
  expect_gate "$SITE/"
  expect_gate "$SITE/read/00000000-0000-0000-0000-000000000000"
  expect_gate "$SITE/api/v1/books"
  expect_gate "https://www.rotaria.site/"
  expect_through "$SITE/api/v1/health"
  expect_through "$SITE/api/v1/books" token
  if [[ $COVERS == a ]]; then expect_through "$SITE/api/v1/covers/wizard-probe.jpg"; else expect_gate "$SITE/api/v1/covers/wizard-probe.jpg"; fi
  note "530 means Access let the request through and the origin is not running yet."
  if (( BAD )); then
    warn "Do not run make prod-up or the Deploy workflow until every line is ok."
    pending "Access checks failed; fix the application named in the failing line and rerun"
  fi
  step "In a private window open $SITE: an email on the list gets a code, one off the list does not."
  pause "Both emails behaved as expected? Press Enter"
fi
pause

stage "After the first deploy"
pending "acceptance checks of #171 (manual QA E11): tester builds on Android and desktop, preflight from http://tauri.localhost, git grep and dist/ free of the secret, make test-api-boundary"
pending "GUIDE section 8: record the K-R1 answer (covers bypass)"
pause

finish
