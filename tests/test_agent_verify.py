"""L5 semantic verification with the scripted fake transport (T20)."""

from __future__ import annotations

import pytest

from dma.agent.verify import ToVerify, verify_entity
from dma.config import load_config
from dma.llm import LLMClient, ScriptedTransport
from dma.spec.evidence import SamplePair
from dma.spec.models import Column, ExpectedDomain, Mapping
from dma.workspace import Workspace

pytestmark = pytest.mark.unit

MIGRATION = "verify-abc123"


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
        llm, entity="business", items=[_item(1, "stars"), _item(2, "rating")], inputs=["b"]
    )
    assert result.verified["m-001"].verdict == "agree"
    assert result.verified["m-001"].issue is None
    assert result.verified["m-002"].issue == "unit"
    assert result.verified["m-002"].source == "live" and result.missing == {}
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
        llm, entity="business", items=[_item(1, "stars"), _item(2, "rating")], inputs=[]
    )
    assert set(result.verified) == {"m-001"}
    assert "no verdict" in result.missing["m-002"]


def test_a_failed_call_leaves_every_mapping_unverified(client):
    llm, _ = client([{"verdicts": "nope"}])
    result = verify_entity(llm, entity="business", items=[_item(1, "stars")], inputs=[])
    assert result.verified == {}
    assert "L5 call for business failed" in result.missing["m-001"]
