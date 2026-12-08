"""Generate the committed synthetic fixtures (ADR-0015). Deterministic: same seed, same bytes.

    uv run python scripts/make_fixtures.py            # rewrites examples/fixtures/
    uv run python scripts/make_fixtures.py --out DIR  # writes elsewhere (used by tests)

Outputs:
- yelp_like_50.jsonl: 50 Yelp-business-shaped records with planted problem cases.
- yelp_like_50.cases.yaml: the sidecar listing every planted case. Tests assert against it,
  never against line numbers.
- generic_nested_20.jsonl: 20 records with shapes that break naive pipelines.

Every value is synthetic. Nothing here comes from the Yelp dataset.
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

import yaml

SEED = 42
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "examples" / "fixtures"

CITIES = [
    ("Tucson", "AZ", "857"),
    ("Reno", "NV", "895"),
    ("Tampa", "FL", "336"),
    ("Boise", "ID", "837"),
    ("Nashville", "TN", "372"),
]
NAME_WORDS = ["Golden", "Blue", "Corner", "Urban", "Maple", "Harbor", "Sunny", "Copper"]
NAME_KINDS = ["Bistro", "Pizza", "Cafe", "Grill", "Bakery", "Taqueria", "Noodle Bar"]
CATEGORIES = [
    "Restaurants",
    "Pizza",
    "Mexican",
    "Coffee & Tea",
    "Bakeries",
    "Bars",
    "Nightlife",
    "Sandwiches",
    "Breakfast & Brunch",
]
STREETS = ["Main St", "Oak Ave", "Elm Rd", "2nd St", "Park Blvd"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False)


def _parking(rng: random.Random) -> str:
    flags = {k: rng.choice([True, False]) for k in ("garage", "street", "validated", "lot")}
    return "{" + ", ".join(f"'{k}': {v}" for k, v in flags.items()) + "}"


def _attributes(rng: random.Random) -> dict | None:
    if rng.random() < 0.1:
        return None
    attrs = {
        "RestaurantsTakeOut": rng.choice(["True", "False", "None"]),
        "WiFi": rng.choice(["u'free'", "u'no'", "'paid'", "None"]),
        "BusinessParking": _parking(rng),
    }
    if rng.random() < 0.5:
        attrs["RestaurantsPriceRange2"] = rng.choice(["1", "2", "3", "4"])
    return attrs


def _hours(rng: random.Random) -> dict | None:
    if rng.random() < 0.15:
        return None
    open_h, close_h = rng.choice([7, 8, 11]), rng.choice([17, 21, 22])
    days = DAYS[: rng.choice([5, 6, 7])]
    return {d: f"{open_h}:0-{close_h}:{rng.choice(['0', '30'])}" for d in days}


def _business(rng: random.Random, business_id: str | None, name: str | None = None) -> dict:
    city, state, zip3 = rng.choice(CITIES)
    cats = rng.sample(CATEGORIES, rng.choice([1, 2, 3]))
    return {
        "business_id": business_id,
        "name": name or f"{rng.choice(NAME_WORDS)} {rng.choice(NAME_KINDS)}",
        "address": f"{rng.randint(1, 9999)} {rng.choice(STREETS)}",
        "city": city,
        "state": state,
        "postal_code": f"{zip3}{rng.randint(10, 99)}",
        "latitude": round(rng.uniform(25.0, 45.0), 6),
        "longitude": round(rng.uniform(-120.0, -80.0), 6),
        "stars": rng.choice([1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0]),
        "review_count": rng.randint(3, 900),
        "is_open": rng.choice([0, 1]),
        "attributes": _attributes(rng),
        "categories": ", ".join(cats) if rng.random() > 0.05 else None,
        "hours": _hours(rng),
    }


def yelp_like(seed: int = SEED, size: int = 50) -> tuple[list[str], dict]:
    """Return the fixture's lines and its sidecar."""
    rng = random.Random(seed)
    cases: list[dict] = []
    planted: list[str] = []

    def plant(case: str, line: str, marker: str, detail: str, business_id: str | None) -> None:
        planted.append(line)
        cases.append(
            {"case": case, "business_id": business_id, "raw_contains": marker, "detail": detail}
        )

    rec = _business(rng, "fx_biz_stars_high")
    rec["stars"] = 7.5
    plant(
        "out_of_range_stars",
        _line(rec),
        '"business_id": "fx_biz_stars_high"',
        "stars is 7.5, outside the 1.0-5.0 range",
        "fx_biz_stars_high",
    )

    rec = _business(rng, None, name="Planted Null Id Cafe")
    plant(
        "null_business_id",
        _line(rec),
        '"name": "Planted Null Id Cafe"',
        "business_id is null",
        None,
    )

    rec = _business(rng, "fx_biz_unknown_field")
    rec["loyalty_tier"] = "gold"
    plant(
        "extra_unknown_field",
        _line(rec),
        '"loyalty_tier": "gold"',
        "field loyalty_tier is not in any other record",
        "fx_biz_unknown_field",
    )

    rec = _business(rng, "fx_biz_bad_literal")
    rec["attributes"] = {
        "RestaurantsTakeOut": "True",
        "BusinessParking": "{'garage': False, 'street':",
    }
    plant(
        "malformed_python_literal",
        _line(rec),
        "{'garage': False, 'street':\"",
        "attributes.BusinessParking is a truncated Python-literal dict",
        "fx_biz_bad_literal",
    )

    rec = _business(rng, "fx_biz_empty_attrs")
    rec["attributes"] = {}
    plant(
        "empty_attributes",
        _line(rec),
        '"business_id": "fx_biz_empty_attrs"',
        "attributes is an empty object",
        "fx_biz_empty_attrs",
    )

    truncated = _line(_business(rng, "fx_biz_truncated", name="Planted Truncated Diner"))
    plant(
        "malformed_json",
        truncated[: len(truncated) // 2],
        '"name": "Planted Truncated Diner"',
        "line is cut off mid-record and is not valid JSON",
        "fx_biz_truncated",
    )

    n_normal = size - len(planted) - 2  # the two duplicate cases each add one more line
    normal = [_line(_business(rng, f"fx_biz_{i:04d}")) for i in range(1, n_normal + 1)]

    # A malformed value in a mapped field: one review_count arrives as text. Changed in place,
    # so no other record moves. Spark then reads review_count as a string column.
    bad_count = json.loads(normal[2])
    bad_count["review_count"] = "1,204"
    normal[2] = _line(bad_count)  # not normal[3]: that line is duplicated below
    cases.append(
        {
            "case": "malformed_value",
            "business_id": bad_count["business_id"],
            "raw_contains": '"review_count": "1,204"',
            "detail": "review_count is the text 1,204, which does not convert to a number",
        }
    )

    copied = normal[3]
    planted.append(copied)
    cases.append(
        {
            "case": "exact_duplicate_line",
            "business_id": "fx_biz_0004",
            "raw_contains": '"business_id": "fx_biz_0004"',
            "detail": "the same line appears twice; same _record_hash, different _ingest_id",
        }
    )

    dup_key = _line(_business(rng, "fx_biz_0007", name="Planted Duplicate Key Bistro"))
    planted.append(dup_key)
    cases.append(
        {
            "case": "duplicate_key_different_content",
            "business_id": "fx_biz_0007",
            "raw_contains": '"name": "Planted Duplicate Key Bistro"',
            "detail": "business_id fx_biz_0007 appears on two records with different content",
        }
    )

    lines = normal + planted
    rng.shuffle(lines)
    # Keep the original before its different-content duplicate, so "first by source ordinal"
    # keeps the original. (The exact duplicate is identical, so its order doesn't matter.)
    if lines.index(dup_key) < lines.index(normal[6]):
        lines.remove(dup_key)
        lines.insert(lines.index(normal[6]) + 1, dup_key)

    sidecar = {
        "fixture": "yelp_like_50.jsonl",
        "seed": seed,
        "records": len(lines),
        "note": "Synthetic. Assert against these cases, never against line numbers.",
        "cases": sorted(cases, key=lambda c: c["case"]),
    }
    return lines, sidecar


def generic_nested(seed: int = SEED, size: int = 20) -> list[str]:
    """Shapes that break naive pipelines: arrays of structs, odd keys, all-null, case-only keys."""
    rng = random.Random(seed + 1)
    lines = []
    for i in range(1, size + 1):
        n_items = rng.choice([0, 1, 2, 3]) if i % 7 else None  # some null arrays
        items = (
            None
            if n_items is None
            else [
                {
                    "sku": f"SKU-{rng.randint(100, 999)}",
                    "qty": rng.randint(1, 5),
                    "unit_price": round(rng.uniform(1, 80), 2),
                    "tags": rng.sample(["new", "sale", "bulk", "gift"], rng.choice([0, 1, 2])),
                }
                for _ in range(n_items)
            ]
        )
        record = {
            "id": f"gen_{i:04d}",
            "Status": rng.choice(["ACTIVE", "PAUSED"]),
            "status": rng.choice(["active", "paused", "closed"]),
            "ship-to": {
                "line1": f"{rng.randint(1, 500)} {rng.choice(STREETS)}",
                "line2": rng.choice([None, "Unit 4", "Floor 2"]),
                "post-code": f"{rng.randint(10000, 99999)}",
            },
            "3d_model": rng.choice([None, "cube.stl", "sphere.obj"]),
            "v2_score": round(rng.uniform(0, 1), 3),
            "items": items,
            "meta": {
                "created-at": f"2026-0{rng.randint(1, 9)}-1{rng.randint(0, 9)}T08:00:00Z",
                "source": {"system": rng.choice(["web", "pos"]), "region_code": None},
            },
            "legacy_code": None,
            "notes": None,
        }
        lines.append(_line(record))
    return lines


def write_fixtures(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    lines, sidecar = yelp_like()
    (out / "yelp_like_50.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "yelp_like_50.cases.yaml").write_text(
        yaml.safe_dump(sidecar, sort_keys=False, allow_unicode=True, width=100), encoding="utf-8"
    )
    (out / "generic_nested_20.jsonl").write_text(
        "\n".join(generic_nested()) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    write_fixtures(parser.parse_args().out)


if __name__ == "__main__":
    main()
