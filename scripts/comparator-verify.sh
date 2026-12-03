#!/usr/bin/env bash
# Verify the headline results of formalization.yaml with comparator, which Lean ships as
# `lake comparator` since v4.35.0 (the standalone leanprover/comparator is deprecated).
#
# For each config in comparator/*.json this builds the (trusted, self-contained) challenge module
# and the solution module (the project itself), exports both, and checks that the solution proves
# *exactly* the challenged statements, using no axioms beyond propext, Classical.choice and
# Quot.sound, with the proofs replayed through the Lean kernel.
# See comparator/README.md for what this does and does not establish.
#
# Usage:
#   scripts/comparator-verify.sh [--insecure] [CONFIG_NAME ...]
#
#   CONFIG_NAME   basename without .json (e.g. aRTS_LLN); default: every comparator/*.json.
#   --insecure    build the solution outside comparator's bubblewrap sandbox
#                 (`lake comparator --inadvisably-no-sandbox`). The verdicts are then only
#                 meaningful if you already trust this repository's build not to attack your
#                 system: fine for CI freshness checks of your own repo, NOT fine for judging
#                 someone else's.
#
# Requirements: the project toolchain (elan), Lean v4.35.0 or later, and, unless --insecure,
# bubblewrap (`bwrap`, Linux only) with unprivileged user namespaces or installed setuid root.
# See `lake comparator --help` for the trust assumptions.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

insecure=0
configs=()
for arg in "$@"; do
  case "$arg" in
    --insecure) insecure=1 ;;
    -h|--help) sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) configs+=("$arg") ;;
  esac
done
if [ "${#configs[@]}" -eq 0 ]; then
  for f in "$REPO_ROOT"/comparator/*.json; do
    configs+=("$(basename "$f" .json)")
  done
fi

cd "$REPO_ROOT"
if ! lake comparator --help > /dev/null 2>&1; then
  echo "error: this toolchain has no \`lake comparator\` ($(cat lean-toolchain)); it needs" >&2
  echo "Lean v4.35.0 or later." >&2
  exit 1
fi

flags=()
if [ "$insecure" -eq 1 ]; then
  flags+=(--inadvisably-no-sandbox)
  echo "WARNING: --insecure: no sandboxing; the verdicts assume this repository is not malicious." >&2
elif ! command -v bwrap > /dev/null; then
  echo "error: bwrap not found in PATH. Install bubblewrap (Linux), or pass --insecure if you" >&2
  echo "already trust this repository's build." >&2
  exit 1
fi

# ── run every config ────────────────────────────────────────────────────────────────────────────
failed=()
for name in "${configs[@]}"; do
  config="comparator/$name.json"
  if [ ! -f "$config" ]; then
    echo "error: no such config: $config" >&2
    exit 1
  fi
  echo "── comparator: $config"
  if lake comparator --config "$config" ${flags[@]+"${flags[@]}"}; then
    echo "── PASS: $name"
  else
    echo "── FAIL: $name"
    failed+=("$name")
  fi
done

echo
if [ "${#failed[@]}" -eq 0 ]; then
  echo "All ${#configs[@]} comparator configs verified."
else
  echo "FAILED: ${failed[*]}"
  exit 1
fi
