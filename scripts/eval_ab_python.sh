#!/usr/bin/env bash
# An A/B of two lyra builds on one suite, arms interleaved by repeat.
#
# usage: scripts/eval_ab_python.sh <name_A> <python_A> <tree_A> <commit_A> \
#            <name_B> <python_B> <tree_B> <commit_B> <repeats> <out_A.json> <out_B.json> \
#            [eval_visual args...]
#
# An arm is an interpreter whose `lyra_browser` is that build: the lyra-uat server an
# episode starts is `sys.executable -m lyra_browser`, so the arm's interpreter runs the
# arm's code. Each arm's tree is checked first: its interpreter must import lyra_browser
# from it. The tasks come from this checkout's eval_visual.py for both arms, and each
# result records its arm's commit (`--commit`; an exported tree has no .git).
#
# As in eval_ab.sh, each repeat runs `eval_visual.py --repeats 1` once per arm, the arm
# that goes first alternates (A B, B A, ...), and the parts are joined per arm by
# eval_merge.py.
set -euo pipefail
NAME_A="$1"; PY_A="$2"; TREE_A="$3"; COMMIT_A="$4"
NAME_B="$5"; PY_B="$6"; TREE_B="$7"; COMMIT_B="$8"
REPEATS="$9"; OUT_A="${10}"; OUT_B="${11}"; shift 11
HERE="$(cd "$(dirname "$0")" && pwd)"
for arm in "$PY_A:$TREE_A" "$PY_B:$TREE_B"; do
  py="${arm%%:*}"; tree="$(cd "${arm#*:}" && pwd)"
  where="$("$py" -c 'import lyra_browser, os; print(os.path.realpath(lyra_browser.__file__))')"
  case "$where" in
    "$tree"/*) echo "arm $py runs lyra from $where" ;;
    *) echo "arm $py imports lyra from $where, not from $tree" >&2; exit 2 ;;
  esac
done
PARTS="$(mktemp -d "${TMPDIR:-/tmp}/lyra-ab-XXXXXX")"
for ((r = 0; r < REPEATS; r++)); do
  if ((r % 2 == 0)); then order=(A B); else order=(B A); fi
  for arm in "${order[@]}"; do
    if [[ "$arm" == A ]]; then py="$PY_A"; name="$NAME_A"; commit="$COMMIT_A"
    else py="$PY_B"; name="$NAME_B"; commit="$COMMIT_B"; fi
    echo "== repeat $r, $name"
    "$py" "$HERE/eval_visual.py" "$@" --repeats 1 --commit "$commit" \
      --out "$PARTS/$name-r$r.json"
  done
done
parts_of() { for ((r = 0; r < REPEATS; r++)); do echo "$PARTS/$1-r$r.json"; done; }
# shellcheck disable=SC2046
"$PY_B" "$HERE/eval_merge.py" --out "$OUT_A" $(parts_of "$NAME_A")
# shellcheck disable=SC2046
"$PY_B" "$HERE/eval_merge.py" --out "$OUT_B" $(parts_of "$NAME_B")
echo "parts kept in $PARTS"
