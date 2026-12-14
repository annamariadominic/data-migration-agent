#!/usr/bin/env bash
# A replay_only demo workspace built from a completed migration: its cassettes replay every
# LLM call, its source file is offered for upload, and the completed migration stays in the
# workspace as a fallback that `reset` never removes.
#
#   scripts/replay_demo.sh setup DEMO_DIR SOURCE_WORKSPACE MIGRATION_ID
#   scripts/replay_demo.sh check DEMO_DIR
#   scripts/replay_demo.sh reset DEMO_DIR
#
# setup copies (never moves) SOURCE_WORKSPACE/llm_cache/*.json, the migration and its batch's
# raw files, and writes DEMO_DIR/dma.yaml from this checkout's dma.yaml with only workspace,
# data_dir, cache_mode and the repo paths changed. DEMO_DIR must be new or a demo it made.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
MARKER=.replay-demo
die() { echo "error: $*" >&2; exit 1; }

usage() { sed -n '6,8p' "$0" | sed 's/^#  *//' >&2; exit 2; }

demo_dir() {
  [[ -f "$1/$MARKER" ]] || die "$1 is not a replay demo (no $MARKER): refusing to touch it"
  (cd "$1" && pwd)
}

setup() {
  local demo=$1 source=$2 mid=$3
  [[ -d "$source/migrations/$mid" ]] || die "no migration $mid under $source/migrations"
  compgen -G "$source/llm_cache/*.json" > /dev/null || die "no cassettes in $source/llm_cache"
  if [[ -e "$demo" ]]; then
    [[ -f "$demo/$MARKER" ]] || die "$demo exists and is not a replay demo"
    [[ ! -e "$demo/workspace/migrations/$mid" ]] || die "$demo is already set up: use reset"
  fi
  mkdir -p "$demo/workspace/llm_cache" "$demo/workspace/migrations" "$demo/inputs"
  demo=$(cd "$demo" && pwd)
  printf 'keep %s\n' "$mid" > "$demo/$MARKER"

  cp -p "$source"/llm_cache/*.json "$demo/workspace/llm_cache/"
  # the completed migration, without a running process's leftovers
  rsync -a --exclude '*.pid' --exclude lock.guard --exclude __pycache__ \
    "$source/migrations/$mid" "$demo/workspace/migrations/"
  # the source file under its original name: the batch id hashes name, size and sha256
  cp -p "$source/migrations/$mid"/batches/*/raw/* "$demo/inputs/"
  chmod -R u+w "$demo/workspace/migrations" "$demo/inputs"  # the source may be read-only

  sed -e "s|^workspace: [^ ]*|workspace: $demo/workspace|" \
      -e "s|^data_dir: [^ ]*|data_dir: $demo/inputs|" \
      -e "s|^cache_mode: [^ ]*|cache_mode: replay_only|" \
      -e "s|^dev_spec: [^ ]*|dev_spec: $REPO/examples/specs/business_dev.json|" \
      -e "s|^eval_suite: [^ ]*|eval_suite: $REPO/eval/yelp|" \
      -e "s|^eval_results: [^ ]*|eval_results: $REPO/eval/results|" \
      "$REPO/dma.yaml" > "$demo/dma.yaml"
  (cd "$demo" && find inputs workspace/llm_cache -type f | sort | xargs shasum -a 256) \
    > "$demo/inputs.sha256"
  echo "set up $demo"
  check "$demo"
}

check() {
  local demo; demo=$(demo_dir "$1")
  (cd "$demo" && shasum -a 256 --quiet -c inputs.sha256) || die "a cassette or input changed"
  grep -q '^cache_mode: replay_only' "$demo/dma.yaml" || die "dma.yaml is not replay_only"
  echo "cassettes: $(ls "$demo"/workspace/llm_cache/*.json | wc -l | tr -d ' '), unchanged"
  echo "inputs: $(ls "$demo/inputs" | tr '\n' ' ')"
  echo "migrations: $(ls "$demo/workspace/migrations" | tr '\n' ' ')"
}

reset() {
  local demo; demo=$(demo_dir "$1")
  local keep; keep=$(awk '$1 == "keep" {print $2}' "$demo/$MARKER")
  for dir in "$demo"/workspace/migrations/*/; do
    [[ -d "$dir" ]] || continue
    local mid; mid=$(basename "$dir")
    if grep -qx "$mid" <<< "$keep"; then
      echo "kept $mid"
    else
      rm -rf "$dir" && echo "removed $mid"
    fi
  done
  check "$demo"
}

case "${1:-}" in
  setup) [[ $# -eq 4 ]] || usage; setup "$2" "$3" "$4" ;;
  check) [[ $# -eq 2 ]] || usage; check "$2" ;;
  reset) [[ $# -eq 2 ]] || usage; reset "$2" ;;
  *) usage ;;
esac
