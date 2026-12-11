"""E2E (T26, issue #27): `demo.sh` runs end to end twice from a clean start, each run under
10 minutes, on the committed fixture with its committed cassettes (no API key read, no
provider reached); and its drift step proves each verdict through the service: the same code
reused, an incompatible batch refused. (The demo's replayed design reads `categories` in its
root entity, so no fixture batch is `requires_remap` for it: the partial-publication check is
covered by tests/test_demo.py.)"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "examples" / "fixtures"
FIXTURE = FIXTURES / "yelp_like_50.jsonl"
DRIFT = FIXTURES / "drift" / "yelp_like_50.added_field.jsonl"
LIMIT_SECONDS = 600


def _demo(config_path: Path, drift: Path = DRIFT) -> tuple[subprocess.CompletedProcess[str], float]:
    started = time.monotonic()
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    proc = subprocess.run(
        [
            str(REPO / "demo.sh"),
            "--config",
            str(config_path),
            "--source",
            str(FIXTURE),
            "--drift",
            str(drift),
            "--cassettes",
            str(REPO / "tests" / "cassettes"),
        ],
        capture_output=True,
        text=True,
        timeout=LIMIT_SECONDS * 2,
        env=env,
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
        llm = [line for line in out.splitlines() if line.startswith("   LLM: ")]
        assert len(llm) == 3 and not any(" live " in line for line in llm), llm  # all replayed
        assert "approved by demo-auto-approval" in out
        assert "Automated demo approval (not human review)" in out
        assert "verdict compatible; changes: attributes.`EVCharging` added" in out
        assert out.count(": published") == 2  # the run, then the drift run of the same code
        assert "same approved spec v" in out and ": checked" in out
        assert "demo finished" in out
        migrations = list((workspace / "migrations").iterdir())
        assert len(migrations) == 1, "the demo workspace is reset each run"
        assert (workspace / ".dma-demo-workspace").is_file()
        status = json.loads((workspace.parent / "status.json").read_text())
        assert status["status"] == "finished"


def test_an_incompatible_drift_batch_is_refused_by_the_service(config_path):
    proc, _ = _demo(config_path, FIXTURES / "drift" / "yelp_like_50.renamed_stars.jsonl")
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "verdict incompatible" in proc.stdout
    assert "refused by the service, no run recorded: " in proc.stdout
    assert proc.stdout.count(": published") == 1  # only the first run
