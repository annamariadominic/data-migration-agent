"""What the Drift page says about a drift report: the changes counted, the mappings they reach,
and what can be done about them. Read-only over `DriftReport`; nothing here decides a verdict.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from dma.service.models import DriftReport
from dma.spec.models import MigrationSpec

KINDS = {"added": "Added", "removed": "Removed", "widened": "Modified", "type_changed": "Modified"}


def change_counts(report: DriftReport) -> dict[str, int]:
    counts = {"Added": 0, "Removed": 0, "Modified": 0}
    for change in report.changes:
        counts[KINDS[change.change]] += 1
    return counts


def affected_mappings(report: DriftReport, spec: MigrationSpec | None) -> list[dict[str, Any]]:
    """One row per (mapping, changed path it reads), in mapping order."""
    by_id = {m.mapping_id: m for m in spec.mappings} if spec is not None else {}
    rows = []
    for change in report.changes:
        for mapping_id in change.mappings:
            m = by_id.get(mapping_id)
            rows.append(
                {
                    "mapping": mapping_id,
                    "target": m.target if m is not None else "",
                    "reads": change.path,
                    "change": KINDS[change.change].lower()
                    + (
                        f" ({change.old_type} → {change.new_type})"
                        if change.old_type and change.new_type
                        else ""
                    ),
                    "impact": change.impact,
                }
            )
    return sorted(rows, key=lambda r: (r["mapping"], r["reads"]))


@dataclass(frozen=True)
class Resolution:
    title: str
    detail: str
    available: bool
    """False: named so the reader knows it, but not built yet."""


def resolutions(report: DriftReport) -> list[Resolution]:
    """What can be done with this batch, from what the report found. Only actions the app
    offers today are `available`."""
    out: list[Resolution] = []
    added = [c for c in report.changes if c.change == "added"]
    if report.verdict == "incompatible":
        out.append(
            Resolution(
                "Fix the source or design again",
                "The batch cannot run on the approved spec: "
                + "; ".join(report.reasons or ("see the reasons above",))
                + ". Correct the files, or frame the objective on this batch and design, map "
                "and approve a new spec version.",
                True,
            )
        )
    else:
        blocked = len(report.blocked_tables)
        out.append(
            Resolution(
                "Run the batch on the approved spec",
                "On Runs & Report. "
                + (
                    f"The {blocked} blocked table(s) are skipped and listed in the run's report; "
                    "every other table publishes."
                    if blocked
                    else "Every table can publish."
                )
                + (
                    " Nullable columns whose source went away load as null."
                    if report.warnings
                    else ""
                ),
                True,
            )
        )
    if report.blocked_tables or added or report.verdict == "incompatible":
        out.append(
            Resolution(
                "Design again on this batch",
                "Frame the objective on this batch (Objective), design and check it (Design), "
                "map and review it (Mappings & Review): the new approved spec is pinned to this "
                "batch's contract" + (", and can use the added fields." if added else "."),
                True,
            )
        )
    if report.rename_candidates:
        out.append(
            Resolution(
                "Remap a renamed field",
                f"{len(report.rename_candidates)} removed field(s) look renamed. Pointing their "
                "mappings at the new name is not built yet: design again instead.",
                False,
            )
        )
    if added and report.verdict != "incompatible":
        out.append(
            Resolution(
                "Ignore the added fields",
                f"{len(added)} added field(s) are not mapped and are not loaded; running as is "
                "changes nothing else.",
                True,
            )
        )
    return out
