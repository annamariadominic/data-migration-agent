#!/usr/bin/env bash
# Run the generated pipeline: ./run.sh [config.yaml]   (default: config.yaml next to this file)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${PYTHON:-python}" "$here/run_pipeline.py" --config "${1:-$here/config.yaml}"
