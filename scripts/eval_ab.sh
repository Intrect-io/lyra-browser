#!/usr/bin/env bash
# An A/B of one server setting on the flow suite, arms interleaved by repeat.
#
# usage: scripts/eval_ab.sh <KEY> <VAL_A> <VAL_B> <repeats> <out_A.json> <out_B.json> [eval_visual args...]
#   e.g. scripts/eval_ab.sh LYRA_BROWSER_STEPS_REPLY full compact 5 \
#          docs/measurements/flow-eval/haiku-r5-full.json \
#          docs/measurements/flow-eval/haiku-r5-compact.json \
#          --brain claude-code --model haiku --steps 40 --suite flow --headless-only
#
# Each repeat runs `eval_visual.py --repeats 1` once per arm, and the arm that goes first
# alternates (A B, B A, A B, ...), so time of day and API load fall on both arms alike.
# The parts are then joined per arm by scripts/eval_merge.py. PYTHON picks the
# interpreter (default: python3).
set -euo pipefail
KEY="$1"; A="$2"; B="$3"; REPEATS="$4"; OUT_A="$5"; OUT_B="$6"; shift 6
PY="${PYTHON:-python3}"
HERE="$(cd "$(dirname "$0")" && pwd)"
PARTS="$(mktemp -d "${TMPDIR:-/tmp}/lyra-ab-XXXXXX")"
for ((r = 0; r < REPEATS; r++)); do
  if ((r % 2 == 0)); then order=("$A" "$B"); else order=("$B" "$A"); fi
  for value in "${order[@]}"; do
    echo "== repeat $r, $KEY=$value"
    "$PY" "$HERE/eval_visual.py" "$@" --repeats 1 --server-env "$KEY=$value" \
      --out "$PARTS/$value-r$r.json"
  done
done
parts_of() { for ((r = 0; r < REPEATS; r++)); do echo "$PARTS/$1-r$r.json"; done; }
# shellcheck disable=SC2046
"$PY" "$HERE/eval_merge.py" --out "$OUT_A" $(parts_of "$A")
# shellcheck disable=SC2046
"$PY" "$HERE/eval_merge.py" --out "$OUT_B" $(parts_of "$B")
echo "parts kept in $PARTS"
