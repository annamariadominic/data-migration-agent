"""The repeatable demo (plan T26): raw records to a quality report, then a drifted batch.

    ./demo.sh                       # the Yelp sample, design replayed from data-dir cassettes
    ./demo.sh --record              # once, with API keys: records those cassettes
    ./demo.sh --stop-at-review      # stop for a person to review on the Mappings & Review page
    ./demo.sh --source examples/fixtures/yelp_like_50.jsonl \
              --drift examples/fixtures/drift/yelp_like_50.added_field.jsonl \
              --cassettes tests/cassettes   # the committed fixture and its cassettes

Before anything is deleted, the demo checks its inputs (config, source, drift batch,
cassettes, Java 17+) and that its workspace (`<data_dir>/demo/workspace`) is its own: a folder
carrying the demo's marker file (or empty), not a symlink, and apart from the configured
workspace, the data, the cassettes, the evaluation results and the repository. Then, through
the service, it does what the UI pages show:

1. a migration with the source registered as a batch (landing, contract, profile);
2. the objective confirmed as written (`OBJECTIVE`: the one the cassettes were recorded for);
3. L2 silver design and its data checks. Only the anticipated failure is overridden: a
   primary-key uniqueness check on an entity whose design deduplicates on that key (the source
   plants duplicate keys). Any other failed check stops the demo. Then L3 gold, and L4
   mappings with L5 verification and evidence. In a replay (the default) every LLM answer
   comes from the cassettes, and a transport that refuses every call stands in for the
   providers: no API key is read, no provider is reached;
4. automated demo approval, not human review: every mapping validity allows is approved as
   proposed (flagged target quality and unresolved deferred checks through an explicit,
   justified acknowledgement), every blocked one rejected, the review saved and the spec
   given final approval, each recorded under `demo-auto-approval` (inspectable on the
   Mappings & Review page);
5. the generated pipeline run live on the batch (Spark): every table must publish, with its
   ledger, or the demo fails;
6. the drift batch registered and its drift report read (none is a failure). Compatible: a
   drift run that must reuse the approved spec version and generated code, and publish.
   Requires remap: a drift run that must publish all but the blocked tables, which must be
   blocked. Incompatible: the run is attempted and must be refused by the service, with no
   run recorded.

`--record` runs in `prefer_cache` with the API keys from `--env-file` (or the environment),
then copies every cache entry the run used into the cassette folder and checks that the
folder holds an answer for every call, so a replay reproduces the whole run. Each LLM step
prints where its answers came from (live or replayed; provider or scripted).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import yaml

from dma.config import load_config
from dma.llm.adapters import Completion, Request
from dma.llm.client import cache_key
from dma.service import Service
from dma.service.errors import SpecNotReady
from dma.service.models import RunReport, RunSummary
from dma.service.review import flagged
from dma.spec.design import DesignCheck
from dma.spec.models import MigrationSpec, TargetDesign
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
WHO = "demo-auto-approval"
MARKER = ".dma-demo-workspace"
PATH_KEYS = ("workspace", "data_dir", "dev_spec", "eval_suite", "eval_results")
T = TypeVar("T")


class DemoFailed(RuntimeError):
    pass


@dataclass
class Demo:
    service: Service
    timings: list[tuple[str, float]] = field(default_factory=list)
    calls_seen: int = 0

    def step(self, title: str, action: Callable[[], T]) -> T:
        print(f"\n== {title}", flush=True)
        started = time.monotonic()
        try:
            result = action()
        except DemoFailed:
            raise
        except Exception as exc:  # every failure ends the demo with what went wrong
            raise DemoFailed(f"{title}: {type(exc).__name__}: {exc}") from exc
        seconds = time.monotonic() - started
        self.timings.append((title, seconds))
        print(f"   ({seconds:.1f} s)", flush=True)
        return result

    def llm_calls(self, migration_id: str) -> str:
        """Where the LLM answers since the last look came from, from the call log; any call
        that failed fails the demo."""
        log = self.service.workspace.read_llm_calls(migration_id)
        new, self.calls_seen = log[self.calls_seen :], len(log)
        counts = Counter(
            f"{r['stage']} {r['source']} {r.get('origin') or 'unrecorded'}"
            for r in new
            if not r.get("error")
        )
        failed = [r for r in new if r.get("error")]
        if failed:  # a stage that degraded is not the demo the cassettes or providers give
            first = failed[0]
            raise DemoFailed(
                f"{len(failed)} LLM call(s) failed; first: {first.get('stage')} "
                f"{first.get('provider')}/{first.get('requested_model')}: {first['error']}"
            )
        return ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "no LLM call"


class RefuseLiveCalls:
    """Stands in for every provider in a replay: a call that reaches a transport is a bug."""

    def parse(self, request: Request) -> Completion:
        raise DemoFailed(f"the replay tried a live call to {request.model}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="demo.sh", description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--config", type=Path, default=REPO / "dma.yaml")
    parser.add_argument("--source", type=Path, help="default: the frozen Yelp sample")
    parser.add_argument("--drift", type=Path, help="default: its added_field batch")
    parser.add_argument("--cassettes", type=Path, help="default: <data_dir>/cassettes/demo")
    parser.add_argument("--record", action="store_true", help="call providers, save cassettes")
    parser.add_argument("--env-file", type=Path, default=REPO / ".env", help="keys for --record")
    parser.add_argument(
        "--stop-at-review",
        action="store_true",
        help="stop after mapping, for a person to review in the UI",
    )
    args = parser.parse_args(argv)
    started = time.monotonic()
    plan: Plan | None = None
    try:
        plan = preflight(args)
        _status(plan.demo_dir, "running")
        demo = Demo(open_demo_service(plan, args.record, args.env_file))
        print(f"demo workspace {plan.workspace} ({plan.mode}, {plan.cassette_count} cassette(s))")
        print(f"demo config {plan.demo_dir / 'dma.yaml'}")
        result = run_demo(demo, plan.source, plan.drift, stop_at_review=args.stop_at_review)
        if args.record:
            saved, reused = save_cassettes(demo.service, plan.cassettes)
            print(f"\nrecorded {saved} new cassette(s), {reused} unchanged, in {plan.cassettes}")
    except DemoFailed as exc:
        print(f"\ndemo failed: {exc}", file=sys.stderr)
        if plan is not None:
            _status(plan.demo_dir, "failed", error=str(exc))
        return 1
    except KeyboardInterrupt:
        print("\ndemo interrupted; the next run starts from a clean workspace", file=sys.stderr)
        if plan is not None:
            _status(plan.demo_dir, "interrupted")
        return 130
    total = time.monotonic() - started
    print("\n== Timings")
    for title, seconds in demo.timings:
        print(f"   {seconds:7.1f} s  {title}")
    print(f"   {total:7.1f} s  total")
    _status(plan.demo_dir, result, seconds=round(total, 1))
    print(f"\ndemo {result} in {total:.0f} s")
    return 0


@dataclass(frozen=True)
class Plan:
    raw: dict
    base: Path
    demo_dir: Path
    workspace: Path
    source: Path
    drift: Path
    cassettes: Path
    cassette_files: tuple[Path, ...]
    mode: str

    @property
    def cassette_count(self) -> int:
        return len(self.cassette_files)


def preflight(args: argparse.Namespace) -> Plan:
    """Every check that can fail, before anything is deleted."""
    config = args.config.resolve()
    if not config.is_file():
        raise DemoFailed(f"no config at {config}")
    try:
        settings = load_config(config, env_file=None)
        raw = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        raise DemoFailed(f"cannot load {config}: {exc}") from None
    base = settings.config
    data_dir = base.data_dir.resolve()
    source = (args.source or data_dir / "samples" / f"{SAMPLE}.jsonl").resolve()
    drift = (args.drift or data_dir / "drift" / f"{source.stem}.added_field.jsonl").resolve()
    cassettes = (args.cassettes or data_dir / "cassettes" / "demo").resolve()
    for path, what in ((source, "source"), (drift, "drift batch")):
        if not path.is_file():
            raise DemoFailed(f"no {what} at {path}")
    files = tuple(sorted(cassettes.rglob("*.json"))) if cassettes.is_dir() else ()
    if args.record:
        keys = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
        if not args.env_file.is_file() and not all(os.environ.get(k) for k in keys):
            raise DemoFailed(
                f"--record needs API keys: no {args.env_file}, none in the environment"
            )
    elif not files:
        raise DemoFailed(
            f"no cassettes in {cassettes}; record them once with ./demo.sh --record (API keys)"
        )
    check_cassettes(files)
    check_java()
    demo_dir = data_dir / "demo"
    workspace = demo_dir / "workspace"
    check_workspace(
        workspace,
        {
            "the configured workspace": base.workspace,
            "the source": source,
            "the drift batch": drift,
            "the cassettes": cassettes,
            "the evaluation results": base.eval_results,
            "the samples": data_dir / "samples",
            "the repository": REPO,
        },
    )
    return Plan(
        raw=raw,
        base=config.parent,
        demo_dir=demo_dir,
        workspace=workspace,
        source=source,
        drift=drift,
        cassettes=cassettes,
        cassette_files=files,
        mode="prefer_cache" if args.record else "replay_only",
    )


def check_java() -> None:
    home = os.environ.get("JAVA_HOME")
    java = str(Path(home) / "bin" / "java") if home else "java"
    try:
        proc = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DemoFailed(
            f"Spark needs Java 17 or later and {java} cannot run ({exc}). Install a JDK 17 "
            "(macOS: brew install openjdk@17; Linux: your distribution's openjdk-17 package; "
            "Windows: a Temurin JDK 17) and set JAVA_HOME to it."
        ) from None
    found = re.search(r'version "(\d+)(?:\.(\d+))?', proc.stderr + proc.stdout)
    major = int(found[1]) if found else 0
    if found and major == 1 and found[2]:
        major = int(found[2])  # "1.8.0" is Java 8
    if major < 17:
        raise DemoFailed(
            f"Spark needs Java 17 or later; {java} reports {major or 'no version'}. "
            "Set JAVA_HOME to a JDK 17."
        )


def check_workspace(workspace: Path, protected: dict[str, Path]) -> None:
    """The demo deletes only a folder it made: refuse anything else."""
    for path in (workspace, workspace.parent):
        if path.is_symlink():
            raise DemoFailed(f"{path} is a symlink; the demo will not delete through it")
    resolved = workspace.resolve()
    for what, path in protected.items():
        other = path.resolve()
        if other == resolved or other.is_relative_to(resolved):
            raise DemoFailed(f"the demo workspace {resolved} would hold {what} ({other})")
        if what != "the repository" and resolved.is_relative_to(other):
            raise DemoFailed(f"the demo workspace {resolved} lies inside {what} ({other})")
    if resolved.exists():
        if not resolved.is_dir():
            raise DemoFailed(f"{resolved} exists and is not a folder")
        if not (resolved / MARKER).is_file() and any(resolved.iterdir()):
            raise DemoFailed(
                f"{resolved} exists without the demo's marker file {MARKER}: the demo deletes "
                "only a folder it made"
            )


def check_cassettes(files: tuple[Path, ...]) -> None:
    """Each cassette is a cache entry, named by the key its identity hashes to, and no two
    cassettes (in any subfolder) share a name with different content."""
    problems = []
    seen: dict[str, Path] = {}
    for path in files:
        other = seen.setdefault(path.name, path)
        if other != path and other.read_bytes() != path.read_bytes():
            problems.append(
                f"{path.name}: two different cassettes ({other.parent.name}, {path.parent.name})"
            )
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            key = cache_key(entry["identity"])
        except (ValueError, KeyError, TypeError) as exc:
            problems.append(f"{path.name}: not a cache entry ({type(exc).__name__})")
            continue
        if path.stem != key or entry.get("key") != key:
            problems.append(f"{path.name}: its identity hashes to {key[:12]}…, not its name")
        if "output" not in entry:
            problems.append(f"{path.name}: no output")
    if problems:
        raise DemoFailed("cassettes do not validate: " + "; ".join(problems))


def demo_config(plan: Plan) -> dict:
    """The user's config with every path made absolute against the user's config folder, the
    workspace replaced and the cache mode set. Taken from the YAML `load_config` validated,
    which holds no secrets (it refuses any)."""
    raw = dict(plan.raw)
    for key in PATH_KEYS:
        if raw.get(key) is not None:
            raw[key] = str((plan.base / str(raw[key])).resolve())
    raw["workspace"] = str(plan.workspace)
    raw["cache_mode"] = plan.mode
    return raw


def open_demo_service(plan: Plan, record: bool, env_file: Path) -> Service:
    """A service on a fresh demo workspace, its LLM cache seeded from the cassettes."""
    if plan.workspace.exists():
        shutil.rmtree(plan.workspace)
    plan.workspace.mkdir(parents=True)
    (plan.workspace / MARKER).write_text("made by demo.sh; its next run deletes this folder\n")
    config = plan.demo_dir / "dma.yaml"
    config.write_text(yaml.safe_dump(demo_config(plan), sort_keys=False), encoding="utf-8")
    if record:
        service = Service(load_config(config, env_file=env_file if env_file.is_file() else None))
    else:
        refuse = RefuseLiveCalls()
        service = Service(
            load_config(config, env_file=None), transports={"anthropic": refuse, "openai": refuse}
        )
    cache = service.workspace.llm_cache.root
    cache.mkdir(parents=True, exist_ok=True)
    for cassette in plan.cassette_files:
        shutil.copy(cassette, cache / cassette.name)
    return service


def unexpected_failures(design: TargetDesign, failures: tuple[DesignCheck, ...]) -> list[str]:
    """The failed design checks that are not the anticipated one: a primary-key uniqueness
    check on an entity whose design deduplicates on that very key."""
    entities = {e.name: e for e in design.entities}
    out = []
    for check in failures:
        entity = entities.get(check.entity)
        anticipated = (
            check.check == "primary_key_unique"
            and entity is not None
            and entity.dedup is not None
            and set(entity.dedup.keys or entity.primary_key) == set(entity.primary_key)
        )
        if not anticipated:
            out.append(check.finding)
    return out


def run_demo(demo: Demo, source: Path, drift: Path, *, stop_at_review: bool = False) -> str:
    service = demo.service
    mid = demo.step("New migration", lambda: service.create_migration("demo")).migration_id
    batch = demo.step(
        "Register the source", lambda: service.register_files(mid, [source], copy=True)
    )
    bad = batch.parse_error_count
    print(f"   batch {batch.batch_id}: {batch.record_count} records, {bad} unparseable")
    demo.step("Confirm the objective", lambda: service.confirm_objective(mid, OBJECTIVE))
    design = demo.step("L2 silver design", lambda: service.design_silver(mid))
    print(f"   LLM: {demo.llm_calls(mid)}")
    print(
        f"   design v{design.design_version:03d}: "
        + ", ".join(e.name for e in design.design.entities)
    )
    checks = demo.step("Design data checks (Spark)", lambda: service.check_design(mid))
    print(f"   checks {checks.status}, coverage {checks.coverage}")
    if checks.status == "failed":
        unexpected = unexpected_failures(design.design, checks.failures)
        if unexpected:
            raise DemoFailed("design checks failed unexpectedly: " + "; ".join(unexpected))
        reason = "demo: anticipated duplicate keys, deduplicated by the design; " + "; ".join(
            c.finding for c in checks.failures
        )
        demo.step(
            "Override the anticipated duplicate-key check",
            lambda: service.override_design(mid, design.design_version, reason=reason, who=WHO),
        )
        print(f"   overridden by {WHO}: {reason}")
    gold = demo.step("L3 gold design", lambda: service.design_gold(mid))
    print(f"   LLM: {demo.llm_calls(mid)}")
    print(f"   gold: {', '.join(g.name for g in gold.gold) or 'none'}")
    draft = demo.step("L4 mappings, L5 verification, evidence", lambda: service.map_design(mid))
    print(f"   LLM: {demo.llm_calls(mid)}")
    statuses = Counter(m.review.status for m in draft.mappings)
    print("   " + ", ".join(f"{n} {s}" for s, n in sorted(statuses.items())))
    if stop_at_review:
        print("\n== Stopped for human review")
        for m in draft.mappings:
            if m.review.status in ("needs_review", "blocked"):
                print(f"   {m.target}: {m.review.status}")
        print(
            "   Open the UI on the demo's config, review on Mappings & Review, approve the "
            "spec, then run it from Runs & Report (docs/DEMO.md)."
        )
        return "stopped for review"

    def review() -> MigrationSpec:
        blocked = [m.mapping_id for m in draft.mappings if m.review.status == "blocked"]
        approvable = [m.mapping_id for m in draft.mappings if m.mapping_id not in blocked]
        # target quality that is not clean, or a deferred design check left unresolved, needs
        # an explicit acknowledgement with a justification (ADR-0025), never a plain approve
        deferred = {
            d.mapping_id
            for d in service.deferred_checks(mid, draft)
            if d.status != "resolved" and d.acknowledged is None
        }
        acknowledged = [
            m.mapping_id
            for m in draft.mappings
            if m.mapping_id in approvable and (flagged(m) or m.mapping_id in deferred)
        ]
        plain = [i for i in approvable if i not in acknowledged]
        if plain:
            service.approve_mappings(
                mid, plain, who=WHO, expected=service.review_state(mid).revision
            )
        if acknowledged:
            service.accept_representation(
                mid,
                acknowledged,
                who=WHO,
                justification="automated demo approval, not human review: approved as proposed",
                expected=service.review_state(mid).revision,
            )
        if blocked:
            service.reject_mappings(
                mid,
                blocked,
                who=WHO,
                note="blocked by validity",
                expected=service.review_state(mid).revision,
            )
        service.save_review(mid, who=WHO, expected=service.review_state(mid).revision)
        approved = service.approve_spec(
            mid,
            who=WHO,
            expected=service.review_state(mid).revision,
            note="automated demo approval, not human review",
        )
        kept = [
            m.target
            for m in approved.mappings
            if m.mapping_id in blocked and m.review.status != "rejected"
        ]
        if kept:
            raise DemoFailed(f"blocked mappings were not rejected: {', '.join(kept)}")
        return approved

    approved = demo.step("Automated demo approval (not human review)", review)
    rejected = sum(1 for m in approved.mappings if m.review.status == "rejected")
    print(f"   spec v{approved.spec_version:03d} approved by {WHO}; {rejected} blocked rejected")
    run = demo.step(
        "Run the generated pipeline (Spark)", lambda: service.run_pipeline(mid, batch.batch_id)
    )
    first = require_run(service, mid, run.run_id, "published")
    drifted = demo.step(
        "Register the drift batch", lambda: service.register_files(mid, [drift], copy=True)
    )
    report = service.get_drift_report(mid, drifted.batch_id)
    if report is None:
        raise DemoFailed(f"the drift batch {drifted.batch_id} has no drift report")
    print(
        f"   verdict {report.verdict}; changes: "
        + ", ".join(f"{c.path} {c.change}" for c in report.changes)
    )
    if report.blocked_tables:
        print(f"   blocked: {', '.join(sorted(report.blocked_tables))}")
    if report.verdict == "incompatible":
        before = len(service.list_runs(mid))

        def refused() -> str:
            try:
                service.run_pipeline(mid, drifted.batch_id)
            except SpecNotReady as exc:
                return str(exc)
            raise DemoFailed("the service ran an incompatible batch")

        why = demo.step("Drift run of an incompatible batch (must be refused)", refused)
        if len(service.list_runs(mid)) != before:
            raise DemoFailed("a run was recorded for the incompatible batch")
        print(f"   refused by the service, no run recorded: {why}")
        return "finished"
    expect = "partially_published" if report.blocked_tables else "published"
    drift_run = demo.step(
        "Drift run of the approved code (Spark)",
        lambda: service.run_pipeline(mid, drifted.batch_id),
    )
    second = require_run(service, mid, drift_run.run_id, expect, blocked=set(report.blocked_tables))
    if (second.spec_version, second.code_hash) != (first.spec_version, first.code_hash):
        raise DemoFailed(
            f"the drift run used spec v{second.spec_version} code {second.code_hash}, not "
            f"v{first.spec_version} code {first.code_hash}"
        )
    print(f"   same approved spec v{first.spec_version:03d} and code {first.code_hash}: checked")
    return "finished"


def require_run(
    service: Service, mid: str, run_id: str, status: str, *, blocked: set[str] | None = None
) -> RunSummary:
    """The run as recorded, once it is what the demo expects (`run_problems`)."""
    run = service.get_run(mid, run_id)
    report = service.get_report(mid, run_id)
    show_report(run_id, report)
    problems = run_problems(run, report, status, blocked or set())
    if problems:
        raise DemoFailed(f"run {run_id} is not what the demo expects: " + "; ".join(problems))
    return run


def run_problems(
    run: RunSummary, report: RunReport | None, status: str, blocked: set[str]
) -> list[str]:
    """Why a run is not exactly `status` with every table published but the `blocked` ones
    (which must be blocked), a matching exit code, its ledger and its code hash."""
    if report is None:
        return [f"no report ({run.error or 'no error recorded'})"]
    problems = []
    if run.status != status or report.status != status:
        problems.append(f"status {report.status} (run.json {run.status}), want {status}")
    if (report.exit_code == 0) != (status == "published"):
        problems.append(f"exit code {report.exit_code}")
    for name, table in report.tables.items():
        want = "blocked" if name in blocked else "published"
        if table.status != want:
            why = f": {table.reason}" if table.reason else ""
            problems.append(f"{name} {table.status}, want {want}{why}")
        elif table.status == "published" and not table.path:
            problems.append(f"{name} published without a path")
    missing = blocked - set(report.tables)
    if missing:
        problems.append(f"no table {', '.join(sorted(missing))} in the report")
    if report.ledger is None or report.ledger.status != "written":
        problems.append("ledger not written")
    if not run.code_hash:
        problems.append("no code hash recorded")
    return problems


def show_report(run_id: str, report: RunReport | None) -> None:
    if report is None:
        return
    print(f"   run {run_id}: {report.status}")
    for name, table in report.tables.items():
        counts = f"{table.row_count} rows" if table.row_count is not None else ""
        quarantined = f", {table.quarantined} quarantined" if table.quarantined else ""
        print(f"     {table.layer:6} {name:28} {table.status:10} {counts}{quarantined}")
    if report.ledger is not None:
        print(f"     ledger {report.ledger.status}: {dict(sorted(report.ledger.outcomes.items()))}")


def save_cassettes(service: Service, cassettes: Path) -> tuple[int, int]:
    """Copy every cache entry this run's calls used into the cassette folder, then check the
    folder holds every one: a replay must reproduce the run."""
    cassettes.mkdir(parents=True, exist_ok=True)
    cache = service.workspace.llm_cache.root
    saved = unchanged = 0
    needed: set[str] = set()
    for migration in service.list_migrations():
        for call in service.workspace.read_llm_calls(migration.migration_id):
            if call.get("error"):
                continue
            key = call["cache_key"]
            if key in needed:
                continue
            needed.add(key)
            entry, target = cache / f"{key}.json", cassettes / f"{key}.json"
            if not entry.is_file():
                raise DemoFailed(f"call {key} left no cache entry to record")
            if target.exists():
                if target.read_bytes() != entry.read_bytes():
                    raise DemoFailed(f"cassette {target.name} exists with other content")
                unchanged += 1
                continue
            shutil.copy(entry, target)
            saved += 1
    missing = sorted(k for k in needed if not (cassettes / f"{k}.json").is_file())
    if missing:
        raise DemoFailed(f"the recording misses {len(missing)} call(s)")
    check_cassettes(tuple(cassettes / f"{k}.json" for k in sorted(needed)))
    return saved, unchanged


def _status(demo_dir: Path, status: str, **extra: Any) -> None:
    demo_dir.mkdir(parents=True, exist_ok=True)
    data = {"status": status, "at": datetime.now(UTC).isoformat(timespec="seconds"), **extra}
    (demo_dir / "status.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
