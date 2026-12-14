"""The Drift page's reading of a drift report: counts, affected mappings, honest options."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from dma.service.models import DriftReport, PathChange, RenameCandidate
from dma.ui import drift_view as dv

pytestmark = pytest.mark.unit


def _report(verdict="requires_remap", **kw):
    changes = (
        PathChange(path="stars", change="removed", old_type="double", new_type=None,
                   mappings=("m-002",), impact="blocked"),
        PathChange(path="rating", change="added", old_type=None, new_type="double",
                   impact="unmapped"),
        PathChange(path="count", change="widened", old_type="int", new_type="bigint",
                   mappings=("m-003",), impact="none"),
    )  # fmt: skip
    values = dict(
        batch_id="b2", baseline_batch_id="b1", spec_version=1, schema_fingerprint="x",
        baseline_fingerprint="y", verdict=verdict, changes=changes,
        blocked_tables={"business": "stars was removed"},
    )  # fmt: skip
    return DriftReport(**(values | kw))


def test_changes_are_counted_as_added_removed_and_modified():
    assert dv.change_counts(_report()) == {"Added": 1, "Removed": 1, "Modified": 1}


def test_affected_mappings_name_their_target_from_the_approved_spec():
    spec = NS(mappings=(NS(mapping_id="m-002", target="business.stars"),))
    rows = dv.affected_mappings(_report(), spec)  # type: ignore[arg-type]
    assert rows == [
        {"mapping": "m-002", "target": "business.stars", "reads": "stars", "change": "removed",
         "impact": "blocked"},
        {"mapping": "m-003", "target": "", "reads": "count",
         "change": "modified (int → bigint)", "impact": "none"},
    ]  # fmt: skip


def test_options_offer_what_exists_and_name_what_does_not():
    renamed = _report(
        rename_candidates=(RenameCandidate(removed="stars", added="rating", old_type="double",
                                           new_type="double", similarity=0.9),)
    )  # fmt: skip
    options = {o.title: o for o in dv.resolutions(renamed)}
    assert "1 blocked table(s) are skipped" in options["Run the batch on the approved spec"].detail
    assert options["Design again on this batch"].available
    assert not options["Remap a renamed field"].available
    assert options["Ignore the added fields"].available


def test_an_incompatible_batch_is_never_offered_a_run():
    report = _report("incompatible", reasons=("the root array changed",), blocked_tables={})
    titles = [o.title for o in dv.resolutions(report)]
    assert "Run the batch on the approved spec" not in titles
    assert titles[0] == "Fix the source or design again"
    assert "the root array changed" in dv.resolutions(report)[0].detail
