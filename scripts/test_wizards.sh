#!/usr/bin/env bash
# The owner wizards without a human or the network: every wizard walks all its
# stages in dry run and writes nothing, and the library's env-file upsert,
# prompts, and curl config quoting behave.
set -euo pipefail
cd "$(dirname "$0")/.."

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

die() { echo "FAIL: $1" >&2; exit 1; }

for wizard in backup access posthog monitoring; do
  out=$(PROD_ENV="$WORK/prod" ACCESS_ENV="$WORK/access" MONITORING_ENV="$WORK/mon" \
    scripts/wizard_$wizard.sh --dry-run </dev/null 2>&1) || die "$wizard dry run exited $?: $out"
  total=$(sed -n 's/^TOTAL_STAGES=\([0-9]*\)$/\1/p' "scripts/wizard_$wizard.sh")
  grep -q "Stage $total/$total:" <<<"$out" || die "$wizard did not reach stage $total/$total"
  (( $(grep -c '> Stage ' <<<"$out") == total )) || die "$wizard printed a stage count other than $total"
  grep -q 'Done' <<<"$out" || die "$wizard did not finish"
  [[ -z $(ls -A "$WORK") ]] || die "$wizard dry run wrote $(ls -A "$WORK")"
done

# shellcheck source=scripts/wizard_lib.sh
source scripts/wizard_lib.sh
ENV_FILE="$WORK/env"
printf 'A=1\nB=replace-me\n# note\nC=3\n' > "$ENV_FILE"
write_env B 'x&y\z/"q' >/dev/null
write_env D 4 >/dev/null
write_env B 'again' >/dev/null
[[ $(cat "$ENV_FILE") == $'A=1\nB=again\n# note\nC=3\nD=4' ]] || die "write_env order or upsert: $(cat "$ENV_FILE")"
[[ $(stat -c %a "$ENV_FILE") == 600 ]] || die "write_env mode $(stat -c %a "$ENV_FILE")"
write_env E 'x&y\z/"q' >/dev/null
[[ $(_existing E) == 'x&y\z/"q' ]] || die "write_env kept special characters wrong: $(_existing E)"

ask C "C?" <<<'' >/dev/null;           [[ $C == 3 ]] || die "Enter should keep the saved value, got $C"
ask C "C?" <<<'  7  ' >/dev/null;      [[ $C == 7 ]] || die "input should be trimmed, got '$C'"
ask_secret B "B?" <<<'' >/dev/null;    [[ $B == again ]] || die "ask_secret should keep the saved value"
write_env B replace-me >/dev/null
ask B "B?" <<<'' >/dev/null;           [[ -z $B ]] || die "a placeholder must not be offered, got $B"
ask_until N "N?" '^[0-9]+$' <<<$'abc\n42' >/dev/null; [[ $N == 42 ]] || die "ask_until should retry until valid"

name="$WORK/we\"ird\\name"
printf 'quoted\n' > "$name"
[[ $(printf 'url = %s\n' "$(cfg_quote "file://$name")" | curl -K - -s) == quoted ]] || die "cfg_quote broke a path with a quote and a backslash"

echo "wizards: ok"
