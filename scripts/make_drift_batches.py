"""Generate drift scenario batches from a batch file (issue #25, ADR-0019). Deterministic.

    uv run python scripts/make_drift_batches.py                  # rewrites examples/fixtures/drift/
    uv run python scripts/make_drift_batches.py --input data/sample.jsonl --out data/drift

Each scenario changes every parseable record of the input the same way and keeps every other
line as it is, so a malformed line stays malformed:

- added_field: a new `attributes.EVCharging` in every `attributes` object (a null or missing
  `attributes` is left as it is)
- renamed_stars: `stars` renamed to `rating_value`
- renamed_categories: `categories` renamed to `category_list`
- review_count_as_string: a numeric `review_count` written as a string
- widened_is_open: an integer `is_open` written as a double (1 becomes 1.0)
- categories_as_array: `categories` written as a JSON array of its parts (a type change)
- mixed: added_field, renamed_categories and widened_is_open together

A scenario never overwrites: a record that already holds the field it would write stops the
generator (ScenarioCollision), and values of other types (booleans, objects) are left alone.

Writes `<stem>.<scenario>.jsonl` per scenario. From the committed fixture it also writes
`<stem>.drift.yaml`, the verdicts each scenario is expected to get against
`examples/specs/business_categories_dev.json`. Run on a Yelp sample, the output goes to the data
directory and is never committed (ADR-0015).
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "examples" / "fixtures" / "yelp_like_50.jsonl"
FIXTURE_OUT = REPO / "examples" / "fixtures" / "drift"
SPEC = "examples/specs/business_categories_dev.json"


class ScenarioCollision(ValueError):
    """A scenario would overwrite a field the record already holds."""


def _added_field(record: dict) -> dict:
    attributes = record.get("attributes")
    if not isinstance(attributes, dict):
        return record
    if "EVCharging" in attributes:
        raise ScenarioCollision(f"{record.get('business_id')}: attributes.EVCharging exists")
    return {**record, "attributes": {**attributes, "EVCharging": "True"}}


def _rename(old: str, new: str) -> Callable[[dict], dict]:
    def rename(record: dict) -> dict:
        if old in record and new in record:
            raise ScenarioCollision(f"{record.get('business_id')}: {new} exists")
        return {(new if key == old else key): value for key, value in record.items()}

    return rename


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _as_string(key: str) -> Callable[[dict], dict]:
    def stringify(record: dict) -> dict:
        value = record.get(key)
        return {**record, key: str(value)} if _number(value) else record

    return stringify


def _as_double(key: str) -> Callable[[dict], dict]:
    def widen(record: dict) -> dict:
        value = record.get(key)
        integer = isinstance(value, int) and not isinstance(value, bool)
        return {**record, key: float(value)} if integer else record

    return widen


def _as_array(key: str) -> Callable[[dict], dict]:
    def split(record: dict) -> dict:
        value = record.get(key)
        if not isinstance(value, str):
            return record
        return {**record, key: [part.strip() for part in value.split(",") if part.strip()]}

    return split


def _all(*changes: Callable[[dict], dict]) -> Callable[[dict], dict]:
    def apply(record: dict) -> dict:
        for change in changes:
            record = change(record)
        return record

    return apply


SCENARIOS: dict[str, tuple[str, Callable[[dict], dict]]] = {
    "added_field": ("a new attributes.EVCharging in every record", _added_field),
    "renamed_stars": ("stars renamed to rating_value", _rename("stars", "rating_value")),
    "renamed_categories": (
        "categories renamed to category_list",
        _rename("categories", "category_list"),
    ),
    "review_count_as_string": ("review_count written as a string", _as_string("review_count")),
    "widened_is_open": ("is_open written as a double", _as_double("is_open")),
    "categories_as_array": ("categories written as an array", _as_array("categories")),
    "mixed": (
        "added_field, renamed_categories and widened_is_open together",
        _all(_added_field, _rename("categories", "category_list"), _as_double("is_open")),
    ),
}

ALL_TABLES = ["business", "business_by_category", "business_category", "open_business_by_state"]
# Against SPEC on the committed fixture: hand-written, never derived from a run of the code.
EXPECTED = {
    "added_field": {
        "verdict": "compatible",
        "changes": [{"path": "attributes.`EVCharging`", "change": "added"}],
        "rename_candidates": [],
        "blocked_tables": [],
        "run": "published",
    },
    "renamed_stars": {
        "verdict": "incompatible",
        "changes": [
            {"path": "rating_value", "change": "added"},
            {"path": "stars", "change": "removed"},
        ],
        "rename_candidates": [{"removed": "stars", "added": "rating_value"}],
        "blocked_tables": ALL_TABLES,
        "run": "refused",
        "note": "stars feeds the root entity business, so every table is blocked",
    },
    "renamed_categories": {
        "verdict": "requires_remap",
        "changes": [
            {"path": "categories", "change": "removed"},
            {"path": "category_list", "change": "added"},
        ],
        "rename_candidates": [{"removed": "categories", "added": "category_list"}],
        "blocked_tables": ["business_by_category", "business_category"],
        "run": "partially_published",
        "note": "categories feeds only business_category's row source",
    },
    "review_count_as_string": {
        "verdict": "compatible",
        "changes": [],
        "rename_candidates": [],
        "blocked_tables": [],
        "run": "published",
        "note": "the fixture's review_count is already a string (its planted 1,204), so the "
        "contract does not change; on a sample where it is a number this is a type change",
    },
    "widened_is_open": {
        "verdict": "compatible",
        "changes": [{"path": "is_open", "change": "widened"}],
        "rename_candidates": [],
        "blocked_tables": [],
        "run": "published",
        "note": "bigint to double behind cast(boolean), which reads 1.0 as it read 1; the "
        "run's parse schema reads is_open as a double, so no value becomes null",
    },
    "categories_as_array": {
        "verdict": "requires_remap",
        "changes": [
            {"path": "categories", "change": "type_changed"},
            {"path": "categories[]", "change": "added"},
        ],
        "rename_candidates": [],
        "blocked_tables": ["business_by_category", "business_category"],
        "run": "partially_published",
        "note": "string to array: business_category's split_to_array pre-transform cannot "
        "take an array, so it and its gold are blocked; business still publishes",
    },
    "mixed": {
        "verdict": "requires_remap",
        "changes": [
            {"path": "attributes.`EVCharging`", "change": "added"},
            {"path": "categories", "change": "removed"},
            {"path": "category_list", "change": "added"},
            {"path": "is_open", "change": "widened"},
        ],
        "rename_candidates": [{"removed": "categories", "added": "category_list"}],
        "blocked_tables": ["business_by_category", "business_category"],
        "run": "partially_published",
        "note": "a nested addition, a rename and a widening at once: the rename blocks "
        "business_category, the widening and the addition change nothing that publishes",
    },
}


def _apply(line: str, change: Callable[[dict], dict]) -> str:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return line
    if not isinstance(record, dict):
        return line
    return json.dumps(change(record), ensure_ascii=False)


def write_batches(source: Path, out: Path, *, sidecar: bool) -> list[Path]:
    """Write one batch per scenario into `out` (and the sidecar when asked); return the paths."""
    lines = source.read_text(encoding="utf-8").splitlines()
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, (_, change) in SCENARIOS.items():
        path = out / f"{source.stem}.{name}.jsonl"
        path.write_text("\n".join(_apply(line, change) for line in lines) + "\n", encoding="utf-8")
        written.append(path)
    if sidecar:
        data = {
            "source": source.name,
            "spec": SPEC,
            "note": "Synthetic. Expected drift of each scenario batch from the source batch.",
            "scenarios": [
                {"id": name, "file": f"{source.stem}.{name}.jsonl", "description": what}
                | EXPECTED[name]
                for name, (what, _) in SCENARIOS.items()
            ],
        }
        path = out / f"{source.stem}.drift.yaml"
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100), encoding="utf-8"
        )
        written.append(path)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", type=Path, default=FIXTURE)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    fixture = args.input.resolve() == FIXTURE
    out = args.out or (FIXTURE_OUT if fixture else None)
    if out is None:
        parser.error("--out is required for an input other than the committed fixture")
    for path in write_batches(args.input, out, sidecar=fixture):
        print(path)


if __name__ == "__main__":
    main()
