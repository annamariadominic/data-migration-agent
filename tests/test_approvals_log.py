"""The approvals log and its entries (ADR-0017): validated entries, and a log that tolerates
only what a crash mid-append leaves, refusing any other damage."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from dma.spec.models import Mapping, MigrationSpec, eligible_to_execute
from dma.spec.review import ApprovalEntry
from dma.workspace import ApprovalsLogCorrupt, Workspace

pytestmark = pytest.mark.unit

MID = "log-abc123"


def _entry(n=1, action="approve", ids=("m-001",), **extra):
    return {
        "approval_id": f"a-{n:04d}", "spec_version": 1, "action": action,
        "mapping_ids": list(ids), "who": "ana", "note": None,
        "at": datetime(2026, 12, 1, tzinfo=UTC).isoformat(), **extra,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"action": "final_approval"}, "final approval names no mapping"),
        ({"mapping_ids": []}, "at least one mapping"),
        ({"mapping_ids": ["m-001", "m-001"]}, "more than once"),
        ({"who": "   "}, "who"),
        ({"at": "2026-12-01T00:00:00"}, "time zone"),
    ],
)
def test_an_entry_that_cannot_be_a_review_action_is_refused(change, message):
    with pytest.raises(ValidationError, match=message):
        ApprovalEntry.model_validate(_entry() | change)


def test_a_final_approval_with_no_mappings_is_valid():
    entry = ApprovalEntry.model_validate(_entry(action="final_approval", ids=()))
    assert entry.mapping_ids == ()


@pytest.fixture
def workspace(tmp_path):
    ws = Workspace(tmp_path)
    ws.migration_dir(MID).mkdir(parents=True)
    return ws


def _log(workspace):
    return workspace.migration_dir(MID) / "approvals.jsonl"


def _append(workspace, n):
    return workspace.append_approval(MID, lambda k: _entry(k))


def test_a_crash_tail_is_ignored_and_cut_before_the_next_append(workspace):
    _append(workspace, 1)
    with _log(workspace).open("ab") as handle:
        handle.write(b'{"approval_id": "a-00')  # the process died mid-append
    assert [r["approval_id"] for r in workspace.read_approvals(MID)] == ["a-0001"]
    _append(workspace, 2)
    assert [r["approval_id"] for r in workspace.read_approvals(MID)] == ["a-0001", "a-0002"]
    assert b"a-00\n" not in _log(workspace).read_bytes()  # the half line is gone


def test_damage_inside_the_log_is_refused(workspace):
    _append(workspace, 1)
    _append(workspace, 2)
    text = _log(workspace).read_bytes().split(b"\n")
    _log(workspace).write_bytes(text[0] + b"\nnot json\n" + text[1] + b"\n")
    with pytest.raises(ApprovalsLogCorrupt, match="line 2"):
        workspace.read_approvals(MID)


def test_duplicate_or_out_of_sequence_ids_are_refused(workspace):
    _append(workspace, 1)
    line = _log(workspace).read_bytes()
    _log(workspace).write_bytes(line + line)
    with pytest.raises(ApprovalsLogCorrupt, match="a-0001.*expected a-0002"):
        workspace.read_approvals(MID)


# --- spec validity kept apart from review ---------------------------------------------------


def test_a_blocked_mapping_keeps_its_validity_block_whatever_its_review(hand_written_spec):
    blocked = {
        "mapping_id": "m-009", "target": "business.city", "design_version": 1,
        "source_paths": ["city"], "transform": [{"op": "to_boolean"}],
        "review": {"status": "blocked", "reviewer": "spec_validity", "note": "type mismatch"},
    }  # fmt: skip
    mapping = Mapping.model_validate(blocked)
    assert mapping.invalid == "type mismatch"
    approved = Mapping.model_validate(
        mapping.model_dump(mode="json") | {"review": {"status": "approved"}}
    )
    hand_written_spec["mappings"].append(approved.model_dump(mode="json"))
    spec = MigrationSpec.model_validate(hand_written_spec)
    assert not eligible_to_execute(spec, spec.mappings[-1])
