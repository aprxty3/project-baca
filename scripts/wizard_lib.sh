# shellcheck shell=bash
# Shared library of the owner wizards (scripts/wizard_*.sh): stage progress,
# confirmation gates, hidden secret entry, idempotent env-file upserts, and a
# dry run. Sourced, never run.
#
# --dry-run (or WIZARD_DRY_RUN=1) prints every stage without opening a
# browser, reading input, writing a file, or calling the network; prompts get
# placeholder values and every confirm answers no.

if [[ -t 1 ]] && command -v tput >/dev/null 2>&1 && [[ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]]; then
  BOLD=$(tput bold); DIM=$(tput dim); RESET=$(tput sgr0)
  BLUE=$(tput setaf 4); GREEN=$(tput setaf 2); YELLOW=$(tput setaf 3); RED=$(tput setaf 1)
else
  BOLD=""; DIM=""; RESET=""; BLUE=""; GREEN=""; YELLOW=""; RED=""
fi

DRY_RUN=${WIZARD_DRY_RUN:-0}
for _arg in "$@"; do [[ $_arg == --dry-run ]] && DRY_RUN=1; done
unset _arg

TOTAL_STAGES=0
_STAGE_INDEX=0
ENV_FILE="${ENV_FILE:-.env.production}"
WRITTEN_ENV=()
SKIPPED=()

dry() { [[ $DRY_RUN == 1 ]]; }

_clear() {
  [[ -t 1 ]] && ! dry || return 0
  if command -v tput >/dev/null 2>&1; then tput clear; else printf '\033[2J\033[3J\033[H'; fi
}

banner() {
  _clear
  printf '\n%s%s  %s%s\n' "$BOLD" "$BLUE" "$1" "$RESET"
  printf '%s  %s stages%s\n\n' "$DIM" "$TOTAL_STAGES" "$RESET"
  printf '%s  You drive the browser; this wizard says what to do and stores the\n' "$DIM"
  printf '  values you paste. Ctrl-C stops it; a re-run offers saved values again.%s\n' "$RESET"
  dry && printf '%s  Dry run: nothing is opened, written, or sent.%s\n' "$YELLOW" "$RESET"
  pause "Ready to start?"
}

stage() {
  _clear
  _STAGE_INDEX=$((_STAGE_INDEX + 1))
  printf '\n%s%s> Stage %s/%s: %s%s\n' "$BOLD" "$BLUE" "$_STAGE_INDEX" "$TOTAL_STAGES" "$1" "$RESET"
}

say()  { printf '  %s\n' "$1"; }
step() { printf '  %s-%s %s\n' "$BLUE" "$RESET" "$1"; }
note() { printf '  %s%s%s\n' "$DIM" "$1" "$RESET"; }
warn() { printf '  %s! %s%s\n' "$YELLOW" "$1" "$RESET"; }
ok()   { printf '  %sok%s %s\n' "$GREEN" "$RESET" "$1"; }
fail() { printf '  %sFAIL%s %s\n' "$RED" "$RESET" "$1"; }

# pending "reason" records a step that must wait (a host, a deploy) for the summary.
pending() { SKIPPED+=("$1"); warn "waiting: $1"; }

open_url() {
  local url="$1"
  printf '  %sopen%s %s\n' "$GREEN" "$RESET" "$url"
  dry && return 0
  { if   command -v wslview      >/dev/null 2>&1; then wslview "$url"
    elif command -v explorer.exe >/dev/null 2>&1; then explorer.exe "$url"
    elif command -v xdg-open     >/dev/null 2>&1; then xdg-open "$url"
    elif command -v open         >/dev/null 2>&1; then open "$url"
    else warn "no browser opener; visit it manually: $url"; fi
  } >/dev/null 2>&1 || warn "could not open a browser; visit it manually: $url"
}

pause() {
  printf '  %s%s%s ' "$DIM" "${1:-Press Enter to continue}" "$RESET"
  if dry; then printf '\n'; return 0; fi
  read -r _ || true
}

confirm() {
  local reply=""
  printf '  %s? %s [y/N]%s ' "$YELLOW" "$1" "$RESET"
  if dry; then printf 'n (dry run)\n'; return 1; fi
  read -r reply || true
  [[ "$reply" =~ ^[Yy] ]]
}

_existing() {
  [[ -f "$ENV_FILE" ]] || return 1
  local line; line=$(grep -E "^${1}=" "$ENV_FILE" | tail -n1) || return 1
  printf '%s' "${line#*=}"
}

# _placeholder VALUE: true for the example values of .env.production.example.
_placeholder() { [[ -z $1 || $1 == *replace* || $1 == *'<account-id>'* ]]; }

_read_value() {
  local key="$1" prompt="$2" hidden="$3" current input
  if dry; then
    printf '  %s%s%s <dry-run-%s>\n' "$BOLD" "$prompt" "$RESET" "$key"
    printf -v "$key" 'dry-run-%s' "$key"
    return 0
  fi
  current=$(_existing "$key" || true)
  _placeholder "$current" && current=""
  if [[ -n "$current" ]]; then
    printf '  %s%s%s %s[Enter keeps the saved value]%s ' "$BOLD" "$prompt" "$RESET" "$DIM" "$RESET"
  else
    printf '  %s%s%s ' "$BOLD" "$prompt" "$RESET"
  fi
  if [[ $hidden == 1 ]]; then read -rs input || true; printf '\n'; else read -r input || true; fi
  input="${input#"${input%%[![:space:]]*}"}"
  input="${input%"${input##*[![:space:]]}"}"
  [[ -z "$input" && -n "$current" ]] && input="$current"
  printf -v "$key" '%s' "$input"
}

# ask KEY "Prompt": visible input into $KEY; a saved real value is the default.
ask()        { _read_value "$1" "$2" 0; }
# ask_secret KEY "Prompt": the same with hidden input.
ask_secret() { _read_value "$1" "$2" 1; }

# ask_until KEY "Prompt" REGEX [secret]: asks again until the value matches.
ask_until() {
  local key="$1" prompt="$2" re="$3" hidden="${4:-0}"
  while true; do
    _read_value "$key" "$prompt" "$hidden"
    dry && return 0
    [[ ${!key} =~ $re ]] && return 0
    warn "that does not look right; try again (Ctrl-C to stop)"
  done
}

# prepare_env_file: ENV_FILE exists with mode 600, seeded from the example.
prepare_env_file() {
  dry && { note "would prepare $ENV_FILE (mode 600)"; return 0; }
  if [[ ! -f "$ENV_FILE" ]]; then
    (umask 077; cp .env.production.example "$ENV_FILE")
    ok "created $ENV_FILE from .env.production.example"
  fi
  chmod 600 "$ENV_FILE"
}

# write_env KEY VALUE upserts KEY=VALUE into ENV_FILE, keeping its place and mode 600.
write_env() {
  local key="$1" value="$2" tmp
  if dry; then note "would write $key to $ENV_FILE"; return 0; fi
  [[ -f "$ENV_FILE" ]] || (umask 077; : > "$ENV_FILE")
  tmp=$(mktemp "${ENV_FILE}.XXXXXX")
  KEY="$key" VALUE="$value" awk '
    BEGIN { k = ENVIRON["KEY"]; v = ENVIRON["VALUE"] }
    index($0, k "=") == 1 { if (!done) print k "=" v; done = 1; next }
    { print }
    END { if (!done) print k "=" v }
  ' "$ENV_FILE" > "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$ENV_FILE"
  WRITTEN_ENV+=("$key ($ENV_FILE)")
  ok "wrote $key to $ENV_FILE"
}

# cfg_quote VALUE: VALUE as a double-quoted string of a curl config file.
cfg_quote() { local v=${1//\\/\\\\}; printf '"%s"' "${v//\"/\\\"}"; }

# s3_status METHOD ENDPOINT BUCKET KEY ACCESS_KEY SECRET [UPLOAD_FILE]: the HTTP
# status of one SigV4-signed S3 request (path style, region auto); the body goes
# to $S3_BODY when set. Credentials reach curl on stdin, never in argv.
s3_status() {
  local method=$1 url="${2%/}/$3" key=$4 upload=()
  [[ -n $key ]] && url="$url/$key"
  [[ -n ${7:-} ]] && upload=(--upload-file "$7")
  {
    printf 'user = %s\n' "$(cfg_quote "$5:$6")"
    printf 'aws-sigv4 = "aws:amz:auto:s3"\n'
  } | curl -K - -s -o "${S3_BODY:-/dev/null}" -w '%{http_code}' --max-time 30 \
      -X "$method" "${upload[@]}" "$url" || true
}

finish() {
  _clear
  printf '\n%s%s  Done%s\n' "$BOLD" "$GREEN" "$RESET"
  local w
  for w in "${WRITTEN_ENV[@]}"; do note "wrote $w"; done
  if (( ${#SKIPPED[@]} )); then
    printf '\n'; warn "still open:"
    for s in "${SKIPPED[@]}"; do note "  - $s"; done
  fi
  printf '\n'
}
