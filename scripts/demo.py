"""The repeatable demo (plan T26): raw records to a quality report, then a drifted batch.

    ./demo.sh                       # the Yelp sample, design replayed from data-dir cassettes
    ./demo.sh --record              # once, with API keys: records those cassettes
    ./demo.sh --source examples/fixtures/yelp_like_50.jsonl \
              --drift examples/fixtures/drift/yelp_like_50.added_field.jsonl \
              --cassettes tests/cassettes   # the committed fixture and its cassettes

Every run starts from a clean demo workspace (`<data_dir>/demo/workspace`, deleted first) and
does, through the service, what the UI pages show:

1. a migration with the source registered as a batch (landing, contract, profile);
2. the objective confirmed as written (`OBJECTIVE`: the one the cassettes were recorded for);
3. L2 silver design, its data checks (a failure is overridden with a recorded reason: the
   demo source plants duplicate keys), L3 gold, L4 mappings with L5 verification and
   evidence, all replayed from cassettes in `replay_only` (no API key, no network);
4. review: every mapping validity allows is approved, every blocked one rejected, the review
   saved and the spec given final approval (the demo's stand-in for a person on the
   Mappings & Review page);
5. the generated pipeline run live on the batch (Spark), and its quality report;
6. the drift batch registered, its drift report, and a drift run of the same code (none for
   an incompatible batch, which is refused).

`--record` runs in `prefer_cache` (needs ANTHROPIC_API_KEY and OPENAI_API_KEY in .env) and
copies every cache entry the run used into the cassette folder, so later runs replay it.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from dma.config import load_config
from dma.service import Service, open_service
from dma.spec.models import MigrationSpec
from dma.spec.objective import ObjectiveDraft

REPO = Path(__file__).resolve().parents[1]
SAMPLE = "yelp_academic_dataset_business.sample2000.seed42"
OBJECTIVE = ObjectiveDraft(
    statement="Compare ratings and openness of businesses across cities and categories.",
    inferred=False,
    key_questions=(
        "Which cities have the highest average rating?",
        "How many open businesses are there per category?",
        "How are price ranges distributed by city?",
    ),
)
OVERRIDE = "demo: the source plants duplicate keys; business dedup keeps the first occurrence"
T = TypeVar("T")


class DemoFailed(RuntimeError):
    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="demo.sh", description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--config", type=Path, default=REPO / "dma.yaml")
    parser.add_argument("--source", type=Path, help="default: the frozen Yelp sample")
    parser.add_argument("--drift", type=Path, help="default: its added_field batch")
    parser.add_argument("--cassettes", type=Path, help="default: <data_dir>/cassettes/demo")
    parser.add_argument("--record", action="store_true", help="call providers, save cassettes")
    args = parser.parse_args(argv)
    base = load_config(args.config, env_file=None).config
    data_dir = base.data_dir
    source = (args.source or data_dir / "samples" / f"{SAMPLE}.jsonl").resolve()
    drift = (args.drift or data_dir / "drift" / f"{source.stem}.added_field.jsonl").resolve()
    cassettes = (args.cassettes or data_dir / "cassettes" / "demo").resolve()
    for path, what in ((source, "source"), (drift, "drift batch")):
        if not path.is_file():
            print(f"error: no {what} at {path}", file=sys.stderr)
            return 1
    started = time.monotonic()
    try:
        service = _clean_service(args.config, data_dir / "demo", cassettes, args.record)
        _demo(service, source, drift)
    except DemoFailed as exc:
        print(f"\ndemo failed: {exc}", file=sys.stderr)
        return 1
    if args.record:
        saved = _save_cassettes(service, cassettes)
        print(f"\nrecorded {saved} cassette(s) in {cassettes}")
    print(f"\ndemo finished in {time.monotonic() - started:.0f} s")
    return 0


def _clean_service(config: Path, demo_dir: Path, cassettes: Path, record: bool) -> Service:
    """A service on a fresh demo workspace, its LLM cache seeded from the cassettes, in
    `replay_only` (or `prefer_cache` when recording). Only the demo folder is deleted."""
    workspace = demo_dir / "workspace"
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True)
    text = config.read_text(encoding="utf-8")
    base = config.resolve().parent
    mode = "prefer_cache" if record else "replay_only"
    for key, value in (("workspace", str(workspace)), ("cache_mode", mode)):
        text, n = re.subn(rf"^{key}:.*$", lambda _, v=f"{key}: {value}": v, text, flags=re.M)
        if n != 1:
            raise DemoFailed(f"{config} has no single top-level {key} line")
    for key in ("data_dir", "dev_spec", "eval_results"):  # keep them where the config points
        text = re.sub(
            rf"^{key}:\s*(\S+)",
            lambda m, k=key: f"{k}: {(base / m[1]).resolve()}",
            text,
            flags=re.M,
        )
    demo_config = demo_dir / "dma.yaml"
    demo_config.write_text(text, encoding="utf-8")
    found = sorted(cassettes.rglob("*.json")) if cassettes.is_dir() else []
    if not found and not record:
        raise DemoFailed(
            f"no cassettes in {cassettes}; record them once with ./demo.sh --record "
            "(needs API keys in .env)"
        )
    service = open_service(demo_config, env_file=REPO / ".env" if record else None)
    cache = service.workspace.llm_cache.root
    cache.mkdir(parents=True, exist_ok=True)
    for cassette in found:
        shutil.copy(cassette, cache / cassette.name)
    print(f"demo workspace {workspace} ({mode}, {len(found)} cassette(s))")
    return service


def _step(title: str, action: Callable[[], T]) -> T:
    print(f"\n== {title}", flush=True)
    started = time.monotonic()
    try:
        result = action()
    except Exception as exc:  # every failure ends the demo with what went wrong
        raise DemoFailed(f"{title}: {type(exc).__name__}: {exc}") from exc
    print(f"   ({time.monotonic() - started:.1f} s)", flush=True)
    return result


def _demo(service: Service, source: Path, drift: Path) -> None:
    migration = _step("New migration", lambda: service.create_migration("demo"))
    mid = migration.migration_id
    batch = _step("Register the source", lambda: service.register_files(mid, [source], copy=True))
    print(
        f"   batch {batch.batch_id}: {batch.record_count} records, "
        f"{batch.parse_error_count} unparseable"
    )
    _step("Confirm the objective", lambda: service.confirm_objective(mid, OBJECTIVE))
    design = _step("L2 silver design (replayed)", lambda: service.design_silver(mid))
    print(
        f"   design v{design.design_version:03d}: "
        + ", ".join(e.name for e in design.design.entities)
    )
    checks = _step("Design data checks (Spark)", lambda: service.check_design(mid))
    print(f"   checks {checks.status}, coverage {checks.coverage}")
    if checks.status == "failed":
        _step(
            "Override the failed checks",
            lambda: service.override_design(
                mid, design.design_version, reason=OVERRIDE, who="demo"
            ),
        )
    gold = _step("L3 gold design (replayed)", lambda: service.design_gold(mid))
    print(f"   gold: {', '.join(g.name for g in gold.gold) or 'none'}")
    draft = _step(
        "L4 mappings, L5 verification, evidence (replayed)", lambda: service.map_design(mid)
    )
    statuses: dict[str, int] = {}
    for m in draft.mappings:
        statuses[m.review.status] = statuses.get(m.review.status, 0) + 1
    print("   " + ", ".join(f"{n} {s}" for s, n in sorted(statuses.items())))

    def review() -> MigrationSpec:
        blocked = [m.mapping_id for m in draft.mappings if m.review.status == "blocked"]
        approvable = [m.mapping_id for m in draft.mappings if m.mapping_id not in blocked]
        service.approve_mappings(
            mid, approvable, who="demo", expected=service.review_state(mid).revision
        )
        if blocked:
            service.reject_mappings(
                mid,
                blocked,
                who="demo",
                note="blocked by validity",
                expected=service.review_state(mid).revision,
            )
        service.save_review(mid, who="demo", expected=service.review_state(mid).revision)
        return service.approve_spec(mid, who="demo", expected=service.review_state(mid).revision)

    approved = _step("Review and final approval (demo stand-in for a reviewer)", review)
    print(f"   spec v{approved.spec_version:03d} approved")
    run = _step(
        "Run the generated pipeline (Spark)", lambda: service.run_pipeline(mid, batch.batch_id)
    )
    _report(service, mid, run.run_id)
    drifted = _step(
        "Register the drift batch", lambda: service.register_files(mid, [drift], copy=True)
    )
    report = service.get_drift_report(mid, drifted.batch_id)
    if report is not None:
        print(
            f"   verdict {report.verdict}; changes: "
            + ", ".join(f"{c.path} {c.change}" for c in report.changes)
        )
        if report.blocked_tables:
            print(f"   blocked: {', '.join(sorted(report.blocked_tables))}")
        if report.verdict == "incompatible":
            print("   incompatible: the run is refused")
            return
    drift_run = _step(
        "Drift run, same code (Spark)", lambda: service.run_pipeline(mid, drifted.batch_id)
    )
    _report(service, mid, drift_run.run_id)


def _report(service: Service, mid: str, run_id: str) -> None:
    run = service.get_run(mid, run_id)
    report = service.get_report(mid, run_id)
    if report is None:
        raise DemoFailed(f"run {run_id} wrote no report: {run.error}")
    print(f"   run {run_id}: {report.status}")
    for name, table in report.tables.items():
        counts = f"{table.row_count} rows" if table.row_count is not None else ""
        quarantined = f", {table.quarantined} quarantined" if table.quarantined else ""
        print(f"     {table.layer:6} {name:28} {table.status:10} {counts}{quarantined}")


def _save_cassettes(service: Service, cassettes: Path) -> int:
    """Copy every cache entry this run's calls used into the cassette folder."""
    cassettes.mkdir(parents=True, exist_ok=True)
    cache = service.workspace.llm_cache.root
    saved = 0
    for migration in service.list_migrations():
        for call in service.workspace.read_llm_calls(migration.migration_id):
            key = call.get("cache_key")
            entry = cache / f"{key}.json"
            if key and entry.is_file() and not (cassettes / entry.name).exists():
                shutil.copy(entry, cassettes / entry.name)
                saved += 1
    return saved


if __name__ == "__main__":
    sys.exit(main())
