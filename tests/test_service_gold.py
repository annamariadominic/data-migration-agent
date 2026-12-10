"""Service and CLI: L3 designs gold for a ready design, and the spec carries it (T19)."""

from __future__ import annotations

import pytest
from design_helpers import gold_answer, gold_table, mapping_answer, measurements
from typer.testing import CliRunner

from dma.cli import app
from dma.llm import MissingAPIKey
from dma.service import DesignNotReady, GoldDesignFailed
from dma.spec.design import GoldDesign

pytestmark = pytest.mark.unit

MAPPINGS = [mapping_answer(e) for e in ("order", "order_item", "order_tag")]


def test_l3_writes_gold_once_for_a_ready_design(designed_migration):
    service, mid, transport = designed_migration([gold_answer()])
    gold = service.design_gold(mid)

    assert gold.design_version == 1 and gold.objective_ref == 1
    assert [t.name for t in gold.gold] == ["items_by_customer"]
    assert gold.rejected_gold == () and gold.unanswered_questions == ()
    stored = service.workspace.read_design_file(mid, 1, "gold")
    assert stored is not None and GoldDesign.from_json(stored) == gold
    assert service.design_state(mid).gold == gold
    assert service.design_gold(mid) == gold  # designed once: no second call
    assert len(transport.requests) == 2  # L2, L3


def test_l3_waits_for_the_design_gate(designed_migration):
    service, mid, transport = designed_migration([], checked=False)
    with pytest.raises(DesignNotReady, match="has not been checked against the data yet"):
        service.design_gold(mid)
    with pytest.raises(DesignNotReady):
        service.start_design_gold(mid)
    assert len(transport.requests) == 1


def test_a_key_not_unique_on_the_sample_keeps_gold_from_joining_it(designed_migration):
    duplicated = {"order": {"primary_key": {"complete_rows": 10, "distinct_keys": 5}}}
    service, mid, _ = designed_migration(
        [gold_answer()] * 3, counts=lambda d: measurements(d, **duplicated)
    )
    service.override_design(mid, 1, reason="duplicates are planted")

    gold = service.design_gold(mid)

    assert gold.gold == ()
    assert "order's primary key was not unique" in gold.rejected_gold[0].findings[0]
    assert [q.question_id for q in gold.unanswered_questions] == ["q-001"]
    assert gold.unanswered_questions[0].reason == "its gold table items_by_customer was rejected"


def test_the_spec_from_l4_carries_the_gold_and_it_is_ready(designed_migration):
    unserved = gold_table(
        name="broken",
        serves_questions=["q-001"],
        measures=[{"name": "s", "agg": "sum", "column": "order.customer_name"}],
    )
    service, mid, _ = designed_migration(
        [gold_answer(gold_table(), unserved)] * 3 + MAPPINGS, mode="live"
    )
    service.design_gold(mid)

    spec = service.map_design(mid)

    assert [t.name for t in spec.design.gold] == ["items_by_customer"]
    assert [r.table.name for r in spec.design.rejected_gold] == ["broken"]
    assert spec.design.gold[0].join is not None
    assert service.get_spec(mid) == spec


def test_without_gold_the_spec_has_none(designed_migration):
    service, mid, _ = designed_migration(MAPPINGS)
    spec = service.map_design(mid)
    assert spec.design.gold == () and spec.design.unanswered_questions == ()


def test_a_provider_failure_is_gold_design_failed_and_writes_nothing(designed_migration):
    service, mid, _ = designed_migration([MissingAPIKey("no key")])
    with pytest.raises(GoldDesignFailed, match="gold design \\(L3\\) failed: no key"):
        service.design_gold(mid)
    assert service.workspace.read_design_file(mid, 1, "gold") is None


def test_cli_design_gold_shows_the_tables(designed_migration, config_path, inline_jobs):
    _, mid, _ = designed_migration([gold_answer(unanswered=[("q-001", "x")])])
    result = CliRunner().invoke(app, ["design", "gold", mid, "--config", str(config_path)])
    assert result.exit_code == 0, result.output
    assert "gold (L3, 0 repairs): 1 table, 0 rejected" in result.output
    assert (
        "items_by_customer [q-001]: order_item join order; where order.meta_flag eq True and "
        "order_item.qty is_not_null; by order.customer_name; items=count(*), "
        "skus=count_distinct(order_item.sku)" in result.output
    )
    shown = CliRunner().invoke(app, ["design", "show", mid, "--config", str(config_path)])
    assert "items_by_customer [q-001]" in shown.output


# --- Review remediation: gold after L4, join basis, readiness ---------------------------------


def test_gold_reading_a_blocked_silver_column_is_rejected_and_silver_proceeds(designed_migration):
    blocked_flag = mapping_answer("order")
    blocked_flag["mappings"][3]["transform"] = [{"op": "trim"}]  # meta_flag never type-checks
    overall = gold_table(
        name="orders_overall",
        serves_questions=["q-001"],
        source="order",
        join=None,
        filters=[],
        group_by=[],
        measures=[{"name": "orders", "agg": "count", "column": None}],
    )
    service, mid, _ = designed_migration(
        [gold_answer(gold_table(), overall), *[blocked_flag] * 3, *MAPPINGS[1:]], mode="live"
    )
    service.design_gold(mid)

    spec = service.map_design(mid)

    assert [t.name for t in spec.design.gold] == ["orders_overall"]  # silver and other gold go on
    (moved,) = spec.design.rejected_gold
    assert moved.name == "items_by_customer"
    assert moved.findings == (
        "gold table items_by_customer after L4: it reads order.meta_flag, which no runnable "
        "mapping fills, so it would be all null",
    )
    assert spec.design.unanswered_questions == ()  # q-001 is still served by orders_overall
    stored = service.design_state(mid).gold
    assert [t.name for t in stored.gold] == ["items_by_customer", "orders_overall"]  # L3's own


def test_a_question_only_dependent_gold_served_becomes_unanswered(designed_migration):
    blocked_flag = mapping_answer("order")
    blocked_flag["mappings"][3]["transform"] = [{"op": "trim"}]
    service, mid, _ = designed_migration(
        [gold_answer(), *[blocked_flag] * 3, *MAPPINGS[1:]], mode="live"
    )
    service.design_gold(mid)
    spec = service.map_design(mid)
    assert spec.design.gold == ()
    assert [(u.question_id, u.reason) for u in spec.design.unanswered_questions] == [
        ("q-001", "its gold table items_by_customer reads silver columns L4 could not map")
    ]


def test_join_eligibility_records_measured_uniqueness_apart_from_uniqueness_after_dedup(
    designed_migration,
):
    near = {
        "order": {"rows": 10000, "primary_key": {"complete_rows": 10000, "distinct_keys": 9998}}
    }
    service, mid, _ = designed_migration([gold_answer()], counts=lambda d: measurements(d, **near))
    gold = service.design_gold(mid)

    assert gold.join_basis["order"] == (
        "after dedup: 99.98% of sampled keys distinct, and dedup keeps one row per key"
    )
    assert gold.join_basis["order_item"] == "measured: every sampled key distinct"
    assert [t.name for t in gold.gold] == ["items_by_customer"]  # order has a dedup policy
