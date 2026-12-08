"""The schema fingerprint, shared by the infer_schema job and the readiness checks (ADR-0007).

Pure Python, so the app can recompute a stored contract's fingerprint without Spark.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable


def schema_fingerprint(entries: Iterable[tuple[str, str, bool]]) -> str:
    """16 hex chars of the sha256 of the sorted (path, type, all_null) set."""
    canonical = json.dumps(
        sorted([path, kind, all_null] for path, kind, all_null in entries),
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]
