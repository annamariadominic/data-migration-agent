"""CLI: `dma review` (T22): show the queue, act on mappings, Save review, final approval."""

from __future__ import annotations

import pytest
from design_helpers import mapping_answer
from typer.testing import CliRunner

from dma.cli import app

pytestmark = pytest.mark.unit

ANSWERS = [mapping_answer(e) for e in ("order", "order_item", "order_tag")]
runner = CliRunner()


@pytest.fixture
def mapped(designed_migration, config_path):
    service, mid, _ = designed_migration(ANSWERS)
    spec = service.map_design(mid)

    def cli(*args: str):
        """`dma review ARGS`; an action passes the revision the reviewer last saw."""
        extra = []
        if args[0] in ("approve", "reject", "approve-provisional", "commit", "approve-spec"):
            extra = ["--revision", service.review_state(mid).revision]
        return runner.invoke(app, ["review", *args, *extra, "--config", str(config_path)])

    return service, mid, spec, cli


def test_show_lists_the_queue_with_score_coverage_and_reasons(mapped):
    _, mid, spec, cli = mapped
    result = cli("show", mid)
    assert result.exit_code == 0, result.output
    assert f"spec v001 (agent, draft): {len(spec.mappings)} mappings" in result.output
    first = next(m for m in spec.mappings if m.target == "order.order_id")
    assert f"{first.mapping_id}  order.order_id  needs_review" in result.output
    assert "(1) order.order_id is a key, dedup-key or relationship column" in result.output
    assert "revision 1.0" in result.output
    assert "signals assessed" in result.output
    assert "pending: none" in result.output
    assert "final approval refused:" in result.output


def test_actions_save_and_final_approval(mapped):
    service, mid, spec, cli = mapped
    ids = [m.mapping_id for m in spec.mappings]
    name = next(m.mapping_id for m in spec.mappings if m.target == "order.customer_name")

    rejected = cli("reject", mid, name, "--who", "ana", "--note", "wrong field")
    assert rejected.exit_code == 0, rejected.output
    assert f"a-0001: reject {name} (pending; Save review commits it)" in rejected.output
    approved = cli("approve", mid, *[i for i in ids if i != name], "--who", "ana")
    assert approved.exit_code == 0 and "a-0002: approve" in approved.output
    assert "pending: 2 actions (a-0001, a-0002)" in cli("show", mid).output

    early = cli("approve-spec", mid)
    assert early.exit_code == 1 and "Save review" in early.output

    saved = cli("commit", mid, "--who", "ana")
    assert saved.exit_code == 0, saved.output
    assert "spec v002 (in_review) saved with a-0001, a-0002" in saved.output
    assert cli("commit", mid).exit_code == 1  # nothing left to save

    final = cli("approve-spec", mid, "--who", "ana")
    assert final.exit_code == 0, final.output
    assert "spec v003 approved (a-0003)" in final.output
    assert service.get_spec(mid).status == "approved"


def test_unknown_mapping_exits_with_an_error(mapped):
    _, mid, _, cli = mapped
    result = cli("approve", mid, "m-999")
    assert result.exit_code == 1 and "m-999" in result.output


def test_approve_provisional_with_none_left(mapped):
    _, mid, _, cli = mapped
    result = cli("approve-provisional", mid)
    assert result.exit_code == 1 and "no provisionally accepted" in result.output


def test_an_action_on_a_revision_the_review_left_behind_is_refused(mapped, config_path):
    _, mid, spec, cli = mapped
    name = spec.mappings[0].mapping_id
    assert cli("reject", mid, name).exit_code == 0  # now 1.1
    stale = runner.invoke(
        app, ["review", "commit", mid, "--revision", "1.0", "--config", str(config_path)]
    )
    assert stale.exit_code == 1 and "stale review" in stale.output


def test_evidence_and_earlier_versions_are_shown_read_only(mapped):
    _, mid, spec, cli = mapped
    name = next(m.mapping_id for m in spec.mappings if m.target == "order.customer_name")
    shown = cli("evidence", mid, name)
    assert shown.exit_code == 0, shown.output
    assert "verifier:" in shown.output and "a heuristic, not a probability" in shown.output
    old = cli("show", mid, "--version", "1")
    assert old.exit_code == 0 and "read-only" in old.output
