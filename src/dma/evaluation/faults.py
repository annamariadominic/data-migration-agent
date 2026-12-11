"""The seeded fault injector (plan §Evaluation): `faults.yaml` applied to a JSONL batch; and
the frozen drift scenarios applied the same way.

    uv run python -m dma.evaluation.faults INPUT.jsonl OUTPUT.jsonl

Deterministic for a seed. Each fault perturbs its number of records, drawn from the records
it would genuinely change, and no record carries two faults:

- `set_value`: records holding a value at the path other than the one written;
- `set_null`, `remove_field`: records holding a non-null value there;
- `duplicate_record`: records whose value at the path no other record shares, so the copy is
  the only duplicate of its original and dedup credit is due to the injection alone.

`eligible` narrows the draw further to records the clean run loaded (no pre-existing
violation the fault would be credited for). `set_value`, `set_null` and `remove_field` change
the record where it stands; `duplicate_record` appends an exact copy at the end of the batch,
so every other line keeps its position and its bytes. What was injected where is returned, by
position in the output batch, for scoring; a draw that would change nothing is refused.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dma.evaluation.reference import DriftScenario, Fault, Faults, load_suite
from dma.spec.paths import ELEMENT

_MISSING = object()


@dataclass(frozen=True)
class InjectedRecord:
    fault_id: str
    position: str
    """Where the faulted record sits in the output batch (`L` and its line number)."""
    original: str
    """The record it was made from: the same position, but for a duplicate's copy."""


@dataclass(frozen=True)
class Injection:
    lines: list[str]
    injected: list[InjectedRecord]


def inject_faults(
    lines: list[str], faults: Faults, eligible: Collection[int] | None = None
) -> Injection:
    """`lines` (a JSONL batch, without line endings) with every fault injected. `eligible`:
    1-based line numbers a fault may perturb (default: any). Raises ValueError naming a fault
    with fewer eligible records than it perturbs, or one whose change would be a no-op."""
    rng = random.Random(faults.seed)
    records = {n: _parse(line) for n, line in enumerate(lines, start=1)}
    out = list(lines)
    taken: set[int] = set()
    injected: list[InjectedRecord] = []
    for fault in faults.faults:
        keys = _keys(fault)
        shared = Counter(_canonical(_get(r, keys)) for r in records.values() if r is not None)
        eligible_now = [
            n
            for n, record in records.items()
            if n not in taken
            and record is not None
            and (eligible is None or n in eligible)
            and _changes(fault, _get(record, keys), shared)
        ]
        if len(eligible_now) < fault.records:
            raise ValueError(
                f"{fault.id}: {len(eligible_now)} records it would change at "
                f"{fault.source_path}, fewer than the {fault.records} it perturbs"
            )
        for n in sorted(rng.sample(eligible_now, fault.records)):
            taken.add(n)
            record = records[n]
            assert record is not None
            if fault.injection.kind == "duplicate_record":
                out.append(lines[n - 1])
                injected.append(InjectedRecord(fault.id, _position(len(out)), _position(n)))
                continue
            changed = _apply(record, keys, fault)
            if changed == record:
                raise ValueError(f"{fault.id}: injecting at line {n} changed nothing")
            out[n - 1] = json.dumps(changed, ensure_ascii=False)
            injected.append(InjectedRecord(fault.id, _position(n), _position(n)))
    return Injection(out, injected)


def _changes(fault: Fault, value: Any, shared: Counter) -> bool:
    """Whether injecting `fault` into a record holding `value` at its path is a real change."""
    if value is _MISSING or value is None:
        return False
    kind = fault.injection.kind
    if kind == "set_value":
        return _canonical(value) != _canonical(fault.injection.value)
    if kind == "duplicate_record":
        return shared[_canonical(value)] == 1
    return True


def _canonical(value: Any) -> str:
    return "<missing>" if value is _MISSING else json.dumps(value, sort_keys=True)


def _position(line: int) -> str:
    return f"L{line:06d}"


def _parse(line: str) -> dict | None:
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _keys(fault: Fault) -> list[str]:
    segments = fault.source_path.segments
    if ELEMENT in segments or any(not isinstance(s, str) for s in segments):
        raise ValueError(f"{fault.id}: faults go on paths outside arrays, not {fault.source_path}")
    return [str(s) for s in segments]


def _get(record: Any, keys: list[str]) -> Any:
    for key in keys:
        if not isinstance(record, dict) or key not in record:
            return _MISSING
        record = record[key]
    return record


def _apply(record: dict, keys: list[str], fault: Fault) -> dict:
    """A copy of `record` with the fault's change at its path."""
    copy = json.loads(json.dumps(record))
    parent = copy
    for key in keys[:-1]:
        parent = parent[key]
    kind = fault.injection.kind
    if kind == "set_value":
        parent[keys[-1]] = fault.injection.value
    elif kind == "set_null":
        parent[keys[-1]] = None
    elif kind == "remove_field":
        del parent[keys[-1]]
    return copy


# --- drift scenarios ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Drifted:
    lines: list[str]
    changed: int
    """How many records the perturbation actually changed."""


def apply_drift(lines: list[str], scenario: DriftScenario, seed: int = 42) -> Drifted:
    """`lines` with the scenario's perturbation applied to its share of the parseable records
    (all of them at share 1; a seeded draw otherwise). A record without the path is left as
    it is, and so is one that already holds the path `add_field` or a rename would write, or
    one a rename cannot write to (a parent on the way that is not an object: the original
    value is never dropped). Malformed lines are kept byte for byte. Raises ValueError when
    the perturbation changes no record at all: the scenario would test nothing."""
    p = scenario.perturbation
    keys = [str(s) for s in p.path.segments]
    to = [str(s) for s in p.to.segments] if p.to is not None else None
    rng = random.Random(f"{seed}:{scenario.id}")
    out = list(lines)
    changed_count = 0
    for n, line in enumerate(lines):
        record = _parse(line)
        if record is None or (scenario.share < 1 and rng.random() >= scenario.share):
            continue
        value = _get(record, keys)
        changed = json.loads(json.dumps(record))
        if p.op == "add_field":
            if value is not _MISSING or not _set(changed, keys, p.value):
                continue
        elif p.op == "rename_field":
            assert to is not None
            if value is _MISSING or _get(record, to) is not _MISSING:
                continue
            if not _set(changed, to, value):
                continue
            _delete(changed, keys)
        elif p.op == "stringify":
            if isinstance(value, bool) or not isinstance(value, int | float):
                continue
            _set(changed, keys, json.dumps(value))
        if changed == record:
            continue
        out[n] = json.dumps(changed, ensure_ascii=False)
        changed_count += 1
    if changed_count == 0:
        raise ValueError(f"{scenario.id}: the perturbation changed no record")
    return Drifted(out, changed_count)


def _set(record: dict, keys: list[str], value: Any) -> bool:
    """Write `value` at `keys`; False when a parent on the way is not an object."""
    for key in keys[:-1]:
        record = record.get(key)  # type: ignore[assignment]
        if not isinstance(record, dict):
            return False
    record[keys[-1]] = value
    return True


def _delete(record: dict, keys: list[str]) -> None:
    for key in keys[:-1]:
        record = record[key]
    del record[keys[-1]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dma.evaluation.faults")
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--suite", type=Path, required=True, help="the reference suite")
    args = parser.parse_args(argv)
    lines = args.input.read_text(encoding="utf-8").splitlines()
    result = inject_faults(lines, load_suite(args.suite).faults)
    args.output.write_text("\n".join(result.lines) + "\n", encoding="utf-8")
    for i in result.injected:
        print(f"{i.fault_id}\t{i.position}\t{i.original}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
