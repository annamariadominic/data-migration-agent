#!/usr/bin/env bash
# The repeatable demo (plan T26): see scripts/demo.py and docs/DEMO.md.
#   ./demo.sh            replay the design from <data_dir>/cassettes/demo, run the pipeline live
#   ./demo.sh --record   once, with API keys in .env: record those cassettes
set -euo pipefail
cd "$(dirname "$0")"
# Spark needs Java 17: JAVA_HOME if set, else macOS java_home, else Homebrew's openjdk@17.
if [[ -z "${JAVA_HOME:-}" ]]; then
  JAVA_HOME="$(/usr/libexec/java_home -v 17 2>/dev/null || brew --prefix openjdk@17 2>/dev/null || true)"
  export JAVA_HOME
fi
exec uv run python scripts/demo.py "$@"
