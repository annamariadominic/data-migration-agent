"""L3 gold design driven by the scripted fake client: conversion, the gold validator,
repairs, rejection and unanswered questions (T19, ADR-0020)."""

from __future__ import annotations

import pytest
from design_helpers import frozen_design, gold_answer, gold_table, objective

from dma.agent.gold import MAX_REPAIRS, design_gold
from dma.config import load_config
from dma.llm import LLMClient, LLMOutputInvalid, ScriptedTransport
from dma.workspace import Workspace

pytestmark = pytest.mark.unit

MIGRATION = "gold-abc123"
DESIGN, _ = frozen_design()
ALL_UNIQUE = {e.name for e in DESIGN.entities}


@pytest.fixture
def setup(config_path):
    def make(script, mode="prefer_cache"):
        config = load_config(config_path, env_file=None).config.model_copy(
            update={"cache_mode": mode}
        )
        transport = ScriptedTransport(script)
        client = LLMClient(
            config,
            workspace=Workspace(config.workspace),
            migration_id=MIGRATION,
            transports={"anthropic": transport, "openai": transport},
        )
        return client, transport

    return make


def run(client, unique=ALL_UNIQUE, questions=()):
    return design_gold(
        client,
        objective=objective(*questions),
        entities=DESIGN.entities,
        unique_on_sample=unique,
        inputs=["b" * 16, "design:v001", "objective:v001"],
    )


def test_a_valid_answer_becomes_gold_with_the_join_from_the_declared_key(setup):
    client, transport = setup([gold_answer(unanswered=[("q-002", "no prices in the data")])])
    result = run(client)

    (table,) = result.gold
    assert table.join is not None
    assert table.join.relationship_ref == "order_item.fk_order_item_order"
    assert table.join.on == (("order_id", "order_id"),)
    assert [(f.op, f.value) for f in table.filters] == [("eq", True), ("is_not_null", None)]
    assert table.group_by[0].output == "customer"
    assert result.rejected == ()
    assert [(q.question_id, q.reason) for q in result.unanswered] == [
        ("q-002", "no prices in the data")
    ]
    assert len(result.generation.attempts) == 1 and result.generation.stage == "L3"
    prompt = transport.requests[0].prompt
    assert "q-001: Items per customer?" in prompt and "Name: order_item" in prompt
    assert "eval" not in prompt.lower() and "golden" not in prompt.lower()


def test_a_failing_table_is_repaired_with_its_findings(setup):
    bad = gold_table(measures=[{"name": "s", "agg": "sum", "column": "order.customer_name"}])
    client, transport = setup([gold_answer(bad), gold_answer()])
    result = run(client)

    assert len(result.gold) == 1 and result.rejected == ()
    first, second = result.generation.attempts
    assert first.findings == (
        "gold table items_by_customer: measure s: sum needs a numeric column; "
        "order.customer_name is string",
    )
    assert second.findings == ()
    repair = transport.requests[1].prompt
    assert "sum needs a numeric column" in repair and "<previous_answer>" in repair


def test_a_table_still_failing_after_two_repairs_is_rejected_and_its_question_unanswered(setup):
    bad = gold_table(
        serves_questions=["q-001"],
        filters=[{"column": "order.placed_at", "op": "ge", "value_json": '"last week"'}],
    )
    good = gold_table(
        name="orders_overall",
        serves_questions=["q-002"],
        source="order",
        join=None,
        filters=[],
        group_by=[],
        measures=[{"name": "orders", "agg": "count", "column": None}],
    )
    client, _ = setup([gold_answer(bad, good)] * (MAX_REPAIRS + 1))
    result = run(client)

    assert [t.name for t in result.gold] == ["orders_overall"]
    (rejected,) = result.rejected
    assert rejected.table.name == "items_by_customer"
    assert rejected.findings == (
        "gold table items_by_customer: filter on order.placed_at: 'last week' is not an ISO "
        "timestamp",
    )
    assert [(q.question_id, q.reason) for q in result.unanswered] == [
        ("q-001", "its gold table items_by_customer was rejected")
    ]
    assert len(result.generation.attempts) == MAX_REPAIRS + 1


def test_a_join_to_a_key_not_unique_on_the_sample_is_refused(setup):
    client, _ = setup([gold_answer()] * (MAX_REPAIRS + 1), mode="live")
    result = run(client, unique={"order_item"})
    assert result.gold == ()
    assert (
        "order's primary key was not unique on the validation sample"
        in (result.rejected[0].findings[0])
    )


@pytest.mark.parametrize(
    ("table", "finding"),
    [
        (gold_table(serves_questions=[]), "it cites no question"),
        (gold_table(serves_questions=["q-042"]), "q-042 is not a confirmed question"),
        (
            gold_table(
                join={
                    "to": "order_tag",
                    "on": [{"source_column": "order_id", "dimension_column": "order_id"}],
                }
            ),
            "is not a foreign key from order_item to order_tag; none is declared",
        ),
        (
            gold_table(filters=[{"column": "order.meta_flag", "op": "eq", "value_json": "yes"}]),
            "value_json 'yes' is not JSON",
        ),
        (
            gold_table(filters=[{"column": "order.meta_flag", "op": "in", "value_json": "[]"}]),
            "needs a non-empty list value",
        ),
    ],
)
def test_validator_findings(setup, table, finding):
    client, _ = setup([gold_answer(table)] * (MAX_REPAIRS + 1), mode="live")
    findings = run(client).generation.attempts[0].findings
    assert any(finding in f for f in findings), findings


def test_more_than_three_tables_and_none_at_all_are_findings(setup):
    tables = [gold_table(name=f"t{n}") for n in range(4)]
    client, _ = setup(
        [gold_answer(*tables), {"tables": [], "unanswered_questions": []}, gold_answer()]
    )
    result = run(client)
    first, second, third = result.generation.attempts
    assert first.findings == ("gold table t3: at most three",)
    assert second.findings == ("propose at least one gold table that answers a key question",)
    assert third.findings == () and [t.name for t in result.gold] == ["items_by_customer"]


def test_an_answer_that_does_not_match_the_schema_is_repaired(setup):
    client, _ = setup([LLMOutputInvalid("bad"), gold_answer()])
    result = run(client)
    first, _ = result.generation.attempts
    assert first.cache_key is None and "did not match the output schema" in first.findings[0]
    assert len(result.gold) == 1


def test_every_question_without_a_table_is_unanswered(setup):
    client, _ = setup([gold_answer()])
    result = run(client, questions=("Items per customer?", "Revenue by month?", "Top skus?"))
    assert [(q.question_id, q.reason) for q in result.unanswered] == [
        ("q-002", "no gold table answers it"),
        ("q-003", "no gold table answers it"),
    ]


def test_a_replay_gives_the_same_gold(setup):
    client, _ = setup([gold_answer()])
    first = run(client)
    replay, transport = setup([], mode="replay_only")
    again = run(replay)
    assert again.gold == first.gold and transport.requests == []
    assert again.generation.attempts[0].source == "replayed"


def test_the_prompt_names_entities_a_join_may_not_reach(setup):
    client, transport = setup([gold_answer()] * (MAX_REPAIRS + 2), mode="live")
    run(client, unique={"order_item", "order_tag"})  # every answer joins order: rejected
    assert "Do not join to order: its primary key was not unique" in transport.requests[0].prompt
    run(client)
    assert "Do not join to" not in transport.requests[-1].prompt
