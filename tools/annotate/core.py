"""Pure logic for the annotation tool: locating inputs, the draft store, deterministic source
inspection, building the reference-suite files and validating them.

Nothing here proposes labels. It reads the frozen sample, its contract and profile (all
deterministic), stores what the annotator enters, and serialises it in the ADR-0021 formats.
"""

from __future__ import annotations

import ast
import fcntl
import json
import os
import re
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from dma.config import load_config
from dma.evaluation.benchmark import load_prerequisites, prerequisite_findings
from dma.evaluation.freeze import (
    DATA_DIR_PREFIX,
    FreezeRecord,
    FrozenLocalFile,
    FrozenSample,
    load_freeze,
    sha256_bytes,
    verify_freeze,
)
from dma.evaluation.reference import (
    DONT_CARE,
    DRIFT_KINDS,
    FAULT_CATEGORIES,
    SUITE_FILES,
    DriftScenarios,
    Faults,
    GoldenRecords,
    ReferenceDesign,
    ReferenceMappings,
    ReferenceSuite,
    design_findings,
    dump_yaml,
    golden_findings,
    value_problem,
)
from dma.runtime.reader import SourceFile, file_sha256, read_jsonl
from dma.spec.paths import ELEMENT, EXPLODED, SpecPath

REPO = Path(__file__).resolve().parents[2]
EVAL_DIR = REPO / "eval" / "yelp"  # committed: structure, ids and synthetic values only
FIXTURE_FILE = REPO / "examples" / "fixtures" / "yelp_like_50.jsonl"
FIXTURE_GOLDEN = REPO / "eval" / "fixtures" / "golden_records.yaml"
FREEZE_FILE = EVAL_DIR / "freeze.json"

MAPPINGS_RANGE = (20, 30)
YELP_GOLDEN_RANGE = (10, 15)


# --- Locations --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Locations:
    data_dir: Path
    workspace: Path

    @property
    def draft(self) -> Path:
        return self.data_dir / "eval" / "yelp" / "annotation_draft.json"

    @property
    def backups(self) -> Path:
        return self.data_dir / "eval" / "yelp" / "annotation_backups"

    @property
    def yelp_golden(self) -> Path:
        return self.data_dir / "eval" / "yelp" / "golden_records.yaml"

    def samples(self) -> list[Path]:
        return sorted((self.data_dir / "samples").glob("*.jsonl"))


def locations(data_dir: str | None, workspace: str | None) -> Locations:
    cfg = load_config(REPO / "dma.yaml", env_file=None).config
    return Locations(
        data_dir=Path(data_dir).resolve() if data_dir else cfg.data_dir,
        workspace=Path(workspace).resolve() if workspace else cfg.workspace,
    )


# --- Source records ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    position: str
    raw: str
    record_hash: str | None
    parse_error: str | None
    data: Any  # the parsed record, or None


@dataclass(frozen=True)
class Source:
    name: str
    path: Path
    sha256: str
    records: tuple[Record, ...]


def load_source(path: Path) -> Source:
    """Read a JSONL file with the production reader, so positions and record hashes are exactly
    what landing holds (`_source_position`, `_record_hash`)."""
    sha = file_sha256(path)
    rows = read_jsonl([SourceFile(path=path, relative=path.name, sha256=sha)], source_id="annotate")
    records = []
    for row in rows:
        data = json.loads(row["_raw"]) if row["_parse_error"] is None else None
        records.append(
            Record(
                row["_source_position"], row["_raw"], row["_record_hash"], row["_parse_error"], data
            )
        )
    return Source(path.name, path, sha, tuple(records))


def find_batch_artifacts(workspace: Path, sha256: str) -> tuple[dict | None, dict | None, str]:
    """The newest registered batch made of exactly this file: its contract and profile
    (deterministic outputs of `infer_schema` and the profiler), and where they came from."""
    best: tuple[str, Path] | None = None
    for manifest_path in workspace.glob("migrations/*/batches/*/manifest.json"):
        manifest = json.loads(manifest_path.read_text())
        if [f["sha256"] for f in manifest.get("files", [])] == [sha256]:
            stamp = manifest.get("created_at", "")
            if (manifest_path.parent / "contract.json").is_file() and (
                best is None or stamp > best[0]
            ):
                best = (stamp, manifest_path.parent)
    if best is None:
        return None, None, "no registered batch of this file in the workspace"
    batch_dir = best[1]
    contract = json.loads((batch_dir / "contract.json").read_text())
    where = str(batch_dir.relative_to(workspace))
    profiles = [
        candidate
        for p in sorted((batch_dir.parent.parent / "profiles").glob("*.json"))
        if (candidate := json.loads(p.read_text())).get("batch_id") == batch_dir.name
    ]
    if len(profiles) > 1:  # several sampling settings: do not guess which one is meant
        ids = ", ".join(str(p.get("profile_id")) for p in profiles)
        return contract, None, f"{where} (no profile shown: {len(profiles)} profiles, {ids})"
    return contract, (profiles[0] if profiles else None), where


def values_at(data: Any, path: SpecPath) -> list[Any]:
    """Every value at `path` in one record; `[]` fans out over arrays. A missing key yields
    nothing, a null yields None."""
    current: list[Any] = [data]
    for seg in path.segments:
        nxt: list[Any] = []
        for value in current:
            if seg is ELEMENT:
                if isinstance(value, list):
                    nxt.extend(value)
            elif isinstance(value, dict) and isinstance(seg, str) and seg in value:
                nxt.append(value[seg])
        current = nxt
    return current


def flatten(data: Any, prefix: tuple = ()) -> list[tuple[str, Any]]:
    """Leaf (path, value) pairs in display notation, for showing one record."""
    if isinstance(data, dict) and data:
        out = []
        for key, value in data.items():
            out += flatten(value, prefix + (key,))
        return out
    if isinstance(data, list) and data and prefix:
        out = []
        for i, value in enumerate(data):
            out += [
                (f"{p}  [{i}]" if not isinstance(value, dict | list) else p, v)
                for p, v in flatten(value, prefix + (ELEMENT,))
            ]
        return out
    return [(str(SpecPath(prefix)) if prefix else "(root)", data)]


_LITERAL_START = re.compile(r"^\s*[\[{]")


def embedded_preview(value: Any) -> Any:
    """A string holding a JSON or Python-literal structure, parsed for display only (literal
    evaluation with a length cap, never eval). Anything else: None."""
    if not isinstance(value, str) or len(value) > 5000 or not _LITERAL_START.match(value):
        return None
    try:
        return json.loads(value)
    except ValueError:
        pass
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None


def hash_counts(source: Source) -> Counter:
    return Counter(r.record_hash for r in source.records if r.record_hash)


# --- Path options -----------------------------------------------------------------------------


def contract_paths(contract: dict | None) -> list[str]:
    return [f["path"] for f in contract["fields"]] if contract else []


def contract_types(contract: dict | None) -> dict[str, str]:
    return {f["path"]: f["type"] for f in contract["fields"]} if contract else {}


def mapping_path_options(paths: list[str], explode_path: str | None) -> list[str]:
    """Paths a mapping may read: every contract path, plus `@elem` forms when the target entity
    explodes a path (`@elem` is the element itself, `@elem.x` a field of it)."""
    if not explode_path:
        return paths
    base = SpecPath.parse(explode_path).segments
    elem = ["@elem"]
    for text in paths:
        segs = SpecPath.parse(text).segments
        if len(segs) > len(base) + 1 and segs[: len(base)] == base and segs[len(base)] is ELEMENT:
            elem.append(str(SpecPath((EXPLODED, *segs[len(base) + 1 :]))))
    return elem + paths


# --- Draft store ------------------------------------------------------------------------------


def new_uid() -> str:
    return uuid.uuid4().hex[:10]


def empty_draft() -> dict:
    return {
        "design": {"design_version": 1, "notes": "", "entities": [], "gold": []},
        "mappings": [],
        "golden": {"yelp": [], "fixture": []},
        "faults": {"seed": 42, "faults": []},
        "drift": [],
        "meta": {"created_at": _now(), "updated_at": None, "revision": 0},
    }


class DraftUnreadable(RuntimeError):
    """The draft file exists but cannot be read; it is never replaced by an empty draft."""


class DraftConflict(RuntimeError):
    """The draft on disk changed since this page loaded it (another tab saved)."""


def load_draft(loc: Locations) -> dict:
    """The draft on disk, or an empty one if there is none yet. A file that exists but does not
    parse raises `DraftUnreadable`: nothing overwrites it."""
    if not loc.draft.exists():
        return empty_draft()
    try:
        draft = json.loads(loc.draft.read_text(encoding="utf-8"))
        if not isinstance(draft, dict) or "design" not in draft:
            raise ValueError("not an annotation draft")
    except (OSError, ValueError) as e:
        raise DraftUnreadable(f"{loc.draft}: {e}") from e
    base = empty_draft()
    base.update(draft)
    base["meta"].setdefault("revision", 0)
    return base


def disk_revision(loc: Locations) -> int | None:
    if not loc.draft.exists():
        return None
    return load_draft(loc)["meta"].get("revision", 0)


def save_draft(loc: Locations, draft: dict) -> None:
    """Write the draft atomically (temp file, fsync, rename), refusing if another tab saved
    since `draft` was loaded. The revision check and the write happen under an exclusive lock,
    so two simultaneous saves cannot both pass the check. Keeps the previous file as
    `annotation_draft.previous.json` and a timestamped copy at most every five minutes
    (last 30)."""
    loc.draft.parent.mkdir(parents=True, exist_ok=True)
    with _locked(loc.draft.with_name(".annotation_draft.lock")):
        expected = draft["meta"].get("revision", 0)
        on_disk = disk_revision(loc)
        if on_disk is not None and on_disk != expected:
            raise DraftConflict(
                f"the draft was saved elsewhere (revision {on_disk}, this page has {expected})"
            )
        draft["meta"]["revision"] = expected + 1
        draft["meta"]["updated_at"] = _now()
        text = json.dumps(draft, indent=2, ensure_ascii=False)
        loc.backups.mkdir(exist_ok=True)
        if loc.draft.exists():
            _atomic_write(loc.backups / "annotation_draft.previous.json", loc.draft.read_bytes())
        _atomic_write(loc.draft, text.encode("utf-8"))
        backups = sorted(loc.backups.glob("annotation_draft.2*.json"))
        if not backups or _older_than(backups[-1], 300):
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
            _atomic_write(loc.backups / f"annotation_draft.{stamp}.json", text.encode("utf-8"))
            for old in sorted(loc.backups.glob("annotation_draft.2*.json"))[:-30]:
                old.unlink()


@contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    """An exclusive advisory lock held for the block (POSIX `flock`)."""
    with lock_path.open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write(path: Path, data: bytes) -> None:
    os.replace(_stage(path, data), path)
    _fsync_dir(path.parent)


def _fsync_dir(folder: Path) -> None:
    dir_fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _older_than(path: Path, seconds: int) -> bool:
    return datetime.now().timestamp() - path.stat().st_mtime > seconds


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def strip_uids(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: strip_uids(v) for k, v in value.items() if k != "_uid"}
    if isinstance(value, list):
        return [strip_uids(v) for v in value]
    return value


def next_id(prefix: str, existing: list[str]) -> str:
    numbers = [int(e.split("-")[1]) for e in existing if re.fullmatch(rf"{prefix}-\d+", e)]
    return f"{prefix}-{max(numbers, default=0) + 1:03d}"


# --- Cell values for golden records -----------------------------------------------------------

_NUMERIC_INT = re.compile(r"tinyint|smallint|int|bigint")
_NUMERIC_FLOAT = re.compile(r"float|double|decimal\(\d+,\d+\)")


class CellError(ValueError):
    pass


def parse_cell(text: str | None, column_type: str) -> Any:
    """What an annotator typed, as the expected value: `*` don't care, `null` an explicit null,
    otherwise the value read for the column's type. A blank cell is an error: say `*`. The value
    is then checked with the same rule the reference models apply (`value_problem`): array
    elements, integer bounds, decimal precision."""
    value = _read_cell(text, column_type)
    problem = value_problem(column_type, value)
    if problem:
        raise CellError(problem)
    return value


def _read_cell(text: str | None, column_type: str) -> Any:
    if text is None or str(text).strip() == "":
        raise CellError("blank: enter a value, null, or * (don't care)")
    text = str(text).strip()
    if text == DONT_CARE:
        return DONT_CARE
    if text == "null":
        return None
    if column_type.startswith("array<"):
        try:
            value = json.loads(text)
        except ValueError as e:
            raise CellError(f'{text!r}: write an array as JSON, e.g. ["a", "b"]') from e
        if not isinstance(value, list):
            raise CellError(f"{text!r}: not an array")
        return value
    if column_type == "boolean":
        if text.lower() in ("true", "false"):
            return text.lower() == "true"
        raise CellError(f"{text!r}: write true or false")
    if _NUMERIC_INT.fullmatch(column_type):
        try:
            return int(text)
        except ValueError as e:
            raise CellError(f"{text!r}: not an integer") from e
    if _NUMERIC_FLOAT.fullmatch(column_type):
        try:
            return float(text) if column_type in ("float", "double") else str(Decimal(text))
        except (ValueError, InvalidOperation) as e:
            raise CellError(f"{text!r}: not a number") from e
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        try:
            return json.loads(text)  # a quoted string, e.g. "null" as literal text
        except ValueError as e:
            raise CellError(f"{text!r}: not a valid quoted string") from e
    return text


def format_cell(value: Any) -> str:
    """The inverse of `parse_cell`, for editing a saved value."""
    if value is None:
        return "null"
    if value == DONT_CARE:
        return DONT_CARE
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value in ("null", DONT_CARE, ""):
        return json.dumps(value)
    return str(value)


# --- Building and validating the files --------------------------------------------------------


@dataclass
class Built:
    design: ReferenceDesign | None = None
    mappings: ReferenceMappings | None = None
    faults: Faults | None = None
    drift: DriftScenarios | None = None
    yelp_golden: GoldenRecords | None = None
    fixture_golden: GoldenRecords | None = None
    errors: dict[str, list[str]] | None = None
    findings: list[str] | None = None


def _errors(e: ValidationError) -> list[str]:
    return [
        f"{'.'.join(str(p) for p in err['loc']) or '(file)'}: {err['msg']}" for err in e.errors()
    ]


def design_payload(draft: dict) -> dict:
    d = strip_uids(draft["design"])
    return {
        "origin": "reference",
        "notes": d.get("notes", ""),
        "design": {
            "design_version": d["design_version"],
            "entities": d["entities"],
            "gold": d["gold"],
        },
    }


def incomplete_golden(draft: dict, which: str) -> list[str]:
    return [
        f"{r['occurrence']['position']}: incomplete: {'; '.join(r['_problems'])}"
        for r in draft["golden"][which]
        if r.get("_problems")
    ]


def golden_payload(draft: dict, which: str, source: Source | None) -> dict | None:
    records = [
        {k: v for k, v in r.items() if k not in ("_cells", "_problems")}
        for r in strip_uids(draft["golden"][which])
    ]
    if not records or source is None:
        return None
    return {
        "design_version": draft["design"]["design_version"],
        "source_file": source.name,
        "source_file_sha256": source.sha256,
        "records": records,
    }


def build(draft: dict, yelp: Source | None, fixture: Source | None) -> Built:
    out = Built(errors={})
    assert out.errors is not None
    attempts = {
        "design": (ReferenceDesign, design_payload(draft)),
        "mappings": (
            ReferenceMappings,
            {
                "design_version": draft["design"]["design_version"],
                "mappings": strip_uids(draft["mappings"]),
            },
        ),
        "faults": (Faults, strip_uids(draft["faults"])),
        "drift": (DriftScenarios, {"scenarios": strip_uids(draft["drift"])}),
        "yelp_golden": (GoldenRecords, golden_payload(draft, "yelp", yelp)),
        "fixture_golden": (GoldenRecords, golden_payload(draft, "fixture", fixture)),
    }
    for name, (model, payload) in attempts.items():
        which = {"yelp_golden": "yelp", "fixture_golden": "fixture"}.get(name)
        if which and incomplete_golden(draft, which):
            out.errors[name] = incomplete_golden(draft, which)
            continue
        if payload is None:
            out.errors[name] = ["nothing labelled yet"]
            continue
        try:
            setattr(out, name, model.model_validate(payload))
        except ValidationError as e:
            out.errors[name] = _errors(e)
    findings: list[str] = []
    golden = [g for g in (out.yelp_golden, out.fixture_golden) if g]
    if out.design and out.mappings and out.faults and out.drift:
        suite = ReferenceSuite(
            design=out.design, mappings=out.mappings, faults=out.faults, drift=out.drift
        )
        findings += suite.findings(golden)
    elif out.design:  # partial work: still check the design and golden records against it
        findings += design_findings(out.design)
        for g in golden:
            findings += golden_findings(out.design, g)
    if out.design:
        findings += design_checks(draft)
    out.findings = findings
    return out


def design_checks(draft: dict) -> list[str]:
    """Structural checks the spec models leave to the design validator: keys exist and are not
    nullable, foreign keys point at real columns."""
    out = []
    entities = {e["name"]: e for e in draft["design"]["entities"]}
    for e in entities.values():
        cols = {c["name"]: c for c in e["columns"]}
        for k in e["primary_key"]:
            if k not in cols:
                out.append(f"{e['name']}: primary key {k} is not a column")
            elif cols[k].get("nullable", True):
                out.append(f"{e['name']}: primary key {k} is nullable")
        for fk in e.get("foreign_keys", []):
            ref = entities.get(fk["ref_entity"])
            if ref is None:
                out.append(f"{e['name']}.{fk['name']}: unknown entity {fk['ref_entity']}")
                continue
            ref_cols = {c["name"] for c in ref["columns"]}
            out += [
                f"{e['name']}.{fk['name']}: {c} is not a column of {e['name']}"
                for c in fk["columns"]
                if c not in cols
            ]
            out += [
                f"{e['name']}.{fk['name']}: {c} is not a column of {ref['name']}"
                for c in fk["ref_columns"]
                if c not in ref_cols
            ]
    return out


# --- Hygiene ----------------------------------------------------------------------------------

_YELP_ID = re.compile(r"[A-Za-z0-9_-]{22}")


def hygiene_problems(texts: dict[str, str], yelp: Source | None) -> list[str]:
    """Committed text must hold no record identifier from the real sample (data hygiene)."""
    if yelp is None:
        return []
    ids = {
        v
        for r in yelp.records
        if isinstance(r.data, dict)
        for v in [r.data.get("business_id")]
        if isinstance(v, str)
    }
    out = []
    for name, text in texts.items():
        leaked = sorted(set(_YELP_ID.findall(text)) & ids)
        if leaked:
            out.append(f"{name}: holds {len(leaked)} identifier(s) from the real sample")
    return out


# --- Export -----------------------------------------------------------------------------------


def committed_texts(built: Built) -> dict[str, str]:
    """The committed files' text, by repo-relative path."""
    texts: dict[str, str] = {}
    rel = EVAL_DIR.relative_to(REPO)
    if built.design:
        texts[str(rel / SUITE_FILES["design"])] = built.design.to_json()
    for key, model in (
        ("mappings", built.mappings),
        ("faults", built.faults),
        ("drift", built.drift),
    ):
        if model:
            texts[str(rel / SUITE_FILES[key])] = dump_yaml(model)
    if built.fixture_golden:
        texts[str(FIXTURE_GOLDEN.relative_to(REPO))] = dump_yaml(built.fixture_golden)
    return texts


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


PREREQUISITES = EVAL_DIR / "benchmark_prerequisites.yaml"


class ExportRefused(RuntimeError):
    """Export would write an incomplete suite or overwrite a frozen one: nothing was written."""


def export_problems(draft: dict, built: Built, yelp: Source | None) -> list[str]:
    """Everything that must hold before a single file is written: every acceptance criterion,
    no validation error or cross-file finding, clean data hygiene, and benchmark prerequisites
    that agree with the suite."""
    if yelp is None:
        return ["the frozen sample is not loaded"]
    problems = [f"{label}: {detail}" for label, met, detail in progress(draft, built) if not met]
    problems += [f"{name}: {e}" for name, errs in (built.errors or {}).items() for e in errs]
    problems += built.findings or []
    problems += hygiene_problems(committed_texts(built), yelp)
    if built.design and built.mappings and built.faults and built.drift:
        suite = ReferenceSuite(
            design=built.design, mappings=built.mappings, faults=built.faults, drift=built.drift
        )
        try:
            pre = load_prerequisites(PREREQUISITES.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError) as e:
            problems.append(f"benchmark prerequisites: {e}")
        else:
            problems += [f"benchmark prerequisites: {f}" for f in prerequisite_findings(suite, pre)]
    return problems


def export(
    draft: dict,
    built: Built,
    loc: Locations,
    yelp: Source,
    *,
    corrects: str | None = None,
    corrections: tuple[str, ...] = (),
) -> FreezeRecord:
    """Write the suite, the data-dir golden records and the freeze record, all or nothing.

    Refuses (`ExportRefused`, nothing written) unless `export_problems` is empty, and refuses to
    replace an existing freeze unless `corrects` names the freeze commit it corrects and
    `corrections` say what changed. Every file is staged first, then each is renamed into place
    and `freeze.json` last, so an interrupted export leaves a freeze record that no longer
    verifies. The result is verified before returning."""
    problems = export_problems(draft, built, yelp)
    if problems:
        raise ExportRefused("not exported: " + "; ".join(problems))
    assert built.yelp_golden is not None
    files = {REPO / rel: text.encode("utf-8") for rel, text in committed_texts(built).items()}
    files[PREREQUISITES] = PREREQUISITES.read_bytes()
    golden = dump_yaml(built.yelp_golden).encode("utf-8")
    record = FreezeRecord(
        exported_at=_now(),
        source_sample=FrozenSample(file=yelp.name, sha256=yelp.sha256, records=len(yelp.records)),
        golden_records=FrozenLocalFile(
            path=DATA_DIR_PREFIX + str(loc.yelp_golden.relative_to(loc.data_dir)),
            sha256=sha256_bytes(golden),
            records=len(built.yelp_golden.records),
        ),
        committed_files={
            str(p.relative_to(REPO)): sha256_bytes(b) for p, b in sorted(files.items())
        },
        corrects=corrects,
        corrections=corrections,
    )
    if FREEZE_FILE.exists():
        old = load_freeze(FREEZE_FILE)
        unchanged = (
            old.committed_files == record.committed_files
            and old.golden_records.sha256 == record.golden_records.sha256
        )
        if unchanged:
            return _verified(loc, yelp)
        if not corrects or not corrections:
            raise ExportRefused(
                "a frozen suite exists and this export changes it: a corrective freeze needs the "
                "commit it corrects and what changed and why"
            )
    files[loc.yelp_golden] = golden
    files[FREEZE_FILE] = record.to_json().encode("utf-8")
    staged: list[tuple[Path, Path]] = []
    try:
        for path, data in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            staged.append((_stage(path, data), path))
        for tmp, path in staged:  # freeze.json was added last, so it is renamed last
            os.replace(tmp, path)
            _fsync_dir(path.parent)
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
    return _verified(loc, yelp)


def _verified(loc: Locations, yelp: Source) -> FreezeRecord:
    return verify_freeze(
        REPO,
        FREEZE_FILE,
        also_required=[str(FIXTURE_GOLDEN.relative_to(REPO))],
        data_dir=loc.data_dir,
        sample_dir=yelp.path.parent,
    )


def _stage(path: Path, data: bytes) -> Path:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with tmp.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return tmp


# --- Progress ---------------------------------------------------------------------------------


def progress(draft: dict, built: Built) -> list[tuple[str, bool, str]]:
    """Each acceptance criterion of the issue: (criterion, met, detail)."""
    errs = built.errors or {}
    n_map = len(draft["mappings"])
    n_yelp = len(draft["golden"]["yelp"])
    n_fix = len(draft["golden"]["fixture"])
    cats = {f["category"] for f in draft["faults"]["faults"]}
    kinds = {s["kind"] for s in draft["drift"]}
    entities = len(draft["design"]["entities"])
    lo, hi = MAPPINGS_RANGE
    glo, ghi = YELP_GOLDEN_RANGE
    return [
        (
            "Reference design (TargetDesign, origin: reference) validates",
            built.design is not None,
            f"{entities} entities, {len(draft['design']['gold'])} gold tables"
            + ("" if built.design else f" · {len(errs.get('design', []))} error(s)"),
        ),
        (
            f"{lo}–{hi} reference mappings, valid",
            lo <= n_map <= hi and built.mappings is not None,
            f"{n_map} labelled",
        ),
        (
            "Faults cover the 4 categories",
            built.faults is not None,
            f"{len(cats)}/4: missing {', '.join(sorted(set(FAULT_CATEGORIES) - cats)) or 'none'}",
        ),
        (
            "Drift scenarios: added field, rename, numbers as strings",
            built.drift is not None,
            f"{len(kinds)}/3: missing {', '.join(sorted(set(DRIFT_KINDS) - kinds)) or 'none'}",
        ),
        (
            f"{glo}–{ghi} Yelp golden records, keyed by occurrence",
            glo <= n_yelp <= ghi and built.yelp_golden is not None,
            f"{n_yelp} labelled",
        ),
        (
            "Fixture golden records (committed)",
            built.fixture_golden is not None,
            f"{n_fix} labelled",
        ),
        (
            "Cross-file references consistent",
            built.findings == []
            and all(
                x is not None for x in (built.design, built.mappings, built.faults, built.drift)
            ),
            f"{len(built.findings or [])} finding(s)",
        ),
    ]
