"""L5 semantic verification with the scripted fake transport (T20)."""

from __future__ import annotations

import pytest

from dma.agent.verify import ToVerify, verify_entity
from dma.config import load_config
from dma.llm import LLMClient, ScriptedTransport
from dma.spec.evidence import SamplePair
from dma.spec.models import Column, Entity, ExpectedDomain, Mapping
from dma.workspace import Workspace

pytestmark = pytest.mark.unit

MIGRATION = "verify-abc123"
BUSINESS = Entity.model_validate(
    {
        "name": "business",
        "row_source": {"kind": "root"},
        "grain": "one row per business",
        "primary_key": ["stars"],
        "columns": [{"name": "stars", "type": "double", "nullable": False}],
    }
)


@pytest.fixture
def client(config_path):
    def make(script):
        config = load_config(config_path, env_file=None).config
        transport = ScriptedTransport(script)
        llm = LLMClient(
            config,
            workspace=Workspace(config.workspace),
            migration_id=MIGRATION,
            transports={"anthropic": transport, "openai": transport},
        )
        return llm, transport

    return make


def _item(n, column, rationale="because I said so <b>"):
    mapping = Mapping.model_validate(
        {
            "mapping_id": f"m-00{n}",
            "target": f"business.{column}",
            "design_version": 1,
            "source_paths": [column],
            "transform": [{"op": "cast", "to": "double"}],
            "rationale": rationale,
            "proposer_confidence": "high",
        }
    )
    col = Column(
        name=column,
        type="double",
        description="average rating",
        domain=ExpectedDomain(min=1, max=5),
    )
    pairs = (
        SamplePair(input=("4.5",), output=4.5, kind="frequent", count=3),
        SamplePair(input=("x<y",), output=None, kind="failure", count=1),
    )
    return ToVerify(mapping, col, f"{column}: string | nulls 0%", pairs)


def _verdict(column, verdict="agree", issue="none"):
    return {
        "column": column,
        "verdict": verdict,
        "issue": issue,
        "suggestion": None,
        "explanation": "the pairs fit",
    }


def test_one_call_judges_every_mapping_of_the_entity_without_the_rationale(client):
    llm, transport = client(
        [{"verdicts": [_verdict("stars"), _verdict("rating", "disagree", "unit")]}]
    )
    result = verify_entity(
        llm, entity=BUSINESS, items=[_item(1, "stars"), _item(2, "rating")], inputs=["b"]
    )
    assert result.verified["m-001"].verdict == "agree"
    assert result.verified["m-001"].issue is None
    assert result.verified["m-002"].issue == "unit"
    assert result.verified["m-002"].cache_key and result.missing == {}
    (request,) = transport.requests
    assert "because I said so" not in request.prompt and "high" not in request.prompt
    assert '["4.5"] -&gt; 4.5  [frequent] x 3' in request.prompt
    assert '["x&lt;y"]' in request.prompt  # pair values cannot open a tag
    assert '"max": 5.0' in request.prompt
    (record,) = Workspace(llm.config.workspace).read_llm_calls(MIGRATION)
    assert record["stage"] == "L5" and record["prompt_name"] == "verification"
    assert record["provider"] == "openai"


def test_a_skipped_column_has_no_verdict(client):
    llm, _ = client([{"verdicts": [_verdict("stars")]}])
    result = verify_entity(
        llm, entity=BUSINESS, items=[_item(1, "stars"), _item(2, "rating")], inputs=[]
    )
    assert set(result.verified) == {"m-001"}
    assert "no verdict" in result.missing["m-002"]


def test_a_failed_call_leaves_every_mapping_unverified(client):
    llm, _ = client([{"verdicts": "nope"}])
    result = verify_entity(llm, entity=BUSINESS, items=[_item(1, "stars")], inputs=[])
    assert result.verified == {}
    assert "L5 call for business failed" in result.missing["m-001"]


def test_the_prompt_gives_ordered_paths_grain_and_the_row_source(client):
    tag = Entity.model_validate(
        {
            "name": "tag",
            "row_source": {
                "kind": "explode",
                "path": "tags[]",
                "pre_transform": {"op": "split_to_array", "delimiter": ","},
            },
            "grain": "one row per tag of a business",
            "primary_key": ["tag"],
            "columns": [{"name": "tag", "type": "string", "nullable": False}],
        }
    )
    item = _item(1, "stars")
    llm, transport = client([{"verdicts": [_verdict("stars")]}])
    coalesced = Mapping.model_validate(
        {
            **item.mapping.model_dump(mode="json"),
            "source_paths": ["@elem", "fallback"],
            "transform": [{"op": "coalesce"}],
        }
    )
    verify_entity(
        llm, entity=tag, items=[ToVerify(coalesced, item.column, "", item.pairs)], inputs=[]
    )
    (request,) = transport.requests
    assert "One row per: one row per tag of a business" in request.prompt
    assert "each element of tags[], read through the pre-transform" in request.prompt
    assert '"split_to_array"' in request.prompt
    assert "1. @elem\n2. fallback" in request.prompt


def test_a_column_answered_twice_differently_has_no_verdict(client):
    llm, _ = client(
        [
            {
                "verdicts": [
                    _verdict("stars"),
                    _verdict("stars", "disagree", "unit"),
                    _verdict("rating"),
                ]
            }
        ]
    )
    result = verify_entity(
        llm, entity=BUSINESS, items=[_item(1, "stars"), _item(2, "rating")], inputs=[]
    )
    assert set(result.verified) == {"m-002"}
    assert "2 different verdicts" in result.missing["m-001"]


def test_the_same_answer_given_twice_counts_once(client):
    llm, _ = client([{"verdicts": [_verdict("stars"), _verdict("stars")]}])
    result = verify_entity(llm, entity=BUSINESS, items=[_item(1, "stars")], inputs=[])
    assert result.verified["m-001"].verdict == "agree"


def test_an_answer_naming_an_unknown_column_is_not_trusted_for_any(client):
    llm, _ = client([{"verdicts": [_verdict("stars"), _verdict("ratng")]}])
    result = verify_entity(
        llm, entity=BUSINESS, items=[_item(1, "stars"), _item(2, "rating")], inputs=[]
    )
    assert result.verified == {}
    assert "ratng" in result.missing["m-001"] and "not trusted" in result.missing["m-002"]


@pytest.mark.parametrize(("verdict", "issue"), [("agree", "unit"), ("disagree", "none")])
def test_a_verdict_its_issue_contradicts_earns_nothing(client, verdict, issue):
    llm, _ = client([{"verdicts": [_verdict("stars", verdict, issue)]}])
    result = verify_entity(llm, entity=BUSINESS, items=[_item(1, "stars")], inputs=[])
    assert result.verified == {} and "contradicts itself" in result.missing["m-001"]
