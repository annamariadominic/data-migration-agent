"""E2E (T26, issue #27): `demo.sh` runs end to end twice from a clean start, each run under
10 minutes, on the committed fixture with its committed cassettes (no API key, no network)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "examples" / "fixtures" / "yelp_like_50.jsonl"
DRIFT = REPO / "examples" / "fixtures" / "drift" / "yelp_like_50.added_field.jsonl"
LIMIT_SECONDS = 600


def _demo(config_path: Path) -> tuple[subprocess.CompletedProcess[str], float]:
    started = time.monotonic()
    proc = subprocess.run(
        [
            str(REPO / "demo.sh"),
            "--config",
            str(config_path),
            "--source",
            str(FIXTURE),
            "--drift",
            str(DRIFT),
            "--cassettes",
            str(REPO / "tests" / "cassettes"),
        ],
        capture_output=True,
        text=True,
        timeout=LIMIT_SECONDS * 2,
    )
    return proc, time.monotonic() - started


def test_the_demo_runs_twice_from_a_clean_start_in_under_ten_minutes(config_path):
    workspace = config_path.parent / "datadir" / "demo" / "workspace"
    for attempt in (1, 2):
        proc, seconds = _demo(config_path)
        assert proc.returncode == 0, f"run {attempt}:\n{proc.stdout}\n{proc.stderr}"
        assert seconds < LIMIT_SECONDS, f"run {attempt} took {seconds:.0f} s"
        out = proc.stdout
        assert "replay_only" in out
        assert "spec v" in out and "approved" in out
        assert "verdict compatible; changes: attributes.`EVCharging` added" in out
        assert out.count(": published") == 2  # the run, then the drift run of the same code
        migrations = list((workspace / "migrations").iterdir())
        assert len(migrations) == 1, "the demo workspace is reset each run"
