"""Service: frame the objective with L1 and confirm it as an immutable version (T15, ADR-0017)."""

from __future__ import annotations

import json

import pytest

from dma.config import load_config
from dma.llm import ScriptedTransport
from dma.service import (
    InvalidObjective,
    ObjectiveFramingFailed,
    ObjectiveNotFound,
    Service,
    Upload,
)
from dma.spec.objective import CriticalField, ObjectiveDraft
from dma.spec.paths import SpecPath

pytestmark = pytest.mark.unit

DATA = b'{"id": "a", "stars": 4.5, "city": "X"}\n{"id": "b", "stars": 3.0, "city": "Y"}\n'
FIELDS = [("city", "string"), ("id", "string"), ("stars", "double")]


def proposal(statement="Ratings by city", fields=("stars",)):
    return {
        "statement": statement,
        "use_cases": ["scan"],
        "key_questions": ["Which city rates best?", "How many per city?", "Spread of stars?"],
        "critical_fields": [{"path": p, "reason": "needed"} for p in fields],
        "assumptions": ["stars are 0-5"],
    }


@pytest.fixture
def make(config_path, monkeypatch):
    def infer(landing, out, batch_id):
        contract = {
            "batch_id": batch_id,
            "spark_schema": {"type": "struct", "fields": []},
            "fields": [{"path": p, "type": t, "all_null": False} for p, t in FIELDS],
            "schema_fingerprint": "f" * 16,
            "parseable_records": 2,
            "parse_error_records": 0,
        }
        out.write_text(json.dumps(contract))

    monkeypatch.setattr("dma.service.batches.run_infer_schema", infer)

    def build(script, objective=None):
        transport = ScriptedTransport(script)
        service = Service(
            load_config(config_path, env_file=None),
            transports={"anthropic": transport, "openai": transport},
        )
        m = service.create_migration("objective", objective=objective)
        batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=DATA)])
        return service, m.migration_id, batch.batch_id, transport

    return build


def test_framing_uses_the_batch_profile_and_logs_the_call(make):
    service, mid, bid, transport = make([proposal()], objective="ratings by city")

    (draft,) = service.frame_objective(mid, bid, "ratings by city")

    assert draft.framing is not None and draft.framing.batch_id == bid
    profile = service.get_profile(mid, bid)
    assert draft.framing.profile_id == profile.profile_id
    assert profile.summary() in transport.requests[0].prompt
    (record,) = service.workspace.read_llm_calls(mid)
    assert record["stage"] == "L1" and record["input_artifact_ids"] == sorted(
        [bid, profile.profile_id]
    )


def test_confirming_writes_numbered_immutable_versions(make):
    service, mid, bid, _ = make([proposal(), proposal("Second")])
    (first,) = service.frame_objective(mid, bid, "ratings")

    v1 = service.confirm_objective(mid, first)

    assert v1.objective_version == 1 and v1.parent_version is None and not v1.edited
    assert v1.key_question_ids == ("q-001", "q-002", "q-003")
    assert v1.framing == first.framing and v1.statement == "Ratings by city"
    stored = service.workspace.migration_dir(mid) / "objectives" / "v001.json"
    assert json.loads(stored.read_text())["statement"] == "Ratings by city"

    (second,) = service.frame_objective(mid, bid, "something else")
    edited = second.model_copy(update={"key_questions": ("Only this?",)})
    v2 = service.confirm_objective(mid, edited, edited=True)

    assert (v2.objective_version, v2.parent_version, v2.edited) == (2, 1, True)
    assert service.get_objective(mid) == v2 and service.get_objective(mid, 1) == v1
    assert [o.objective_version for o in service.list_objectives(mid)] == [1, 2]
    assert stored.read_text() == v1.to_json()  # never rewritten


def test_a_critical_field_must_be_a_path_of_the_framing_batch(make):
    service, mid, bid, _ = make([proposal()])
    (draft,) = service.frame_objective(mid, bid, "ratings")
    bad = draft.model_copy(
        update={"critical_fields": (CriticalField(path=SpecPath.parse("nope"), reason="x"),)}
    )
    with pytest.raises(InvalidObjective, match="'nope' is not a path of batch"):
        service.confirm_objective(mid, bad)
    assert service.list_objectives(mid) == []


def test_an_objective_written_by_hand_needs_no_framing(make):
    service, mid, _, _ = make([])
    draft = ObjectiveDraft(statement="Hand", inferred=False, key_questions=("Why?",))
    assert service.confirm_objective(mid, draft).framing is None


def test_no_objective_yet(make):
    service, mid, _, _ = make([])
    with pytest.raises(ObjectiveNotFound):
        service.get_objective(mid)
    with pytest.raises(ObjectiveNotFound):
        service.get_objective(mid, 3)


def test_an_llm_failure_is_a_service_error(make):
    service, mid, bid, _ = make([proposal(fields=("nope",))] * 3)
    with pytest.raises(ObjectiveFramingFailed, match="not a path of the source"):
        service.frame_objective(mid, bid, "ratings")


def test_a_provider_error_is_a_service_error(make):
    import anthropic
    import httpx2 as httpx

    down = anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    service, mid, bid, _ = make([down])
    with pytest.raises(ObjectiveFramingFailed, match="Connection error"):
        service.frame_objective(mid, bid, "ratings")


def test_a_missing_api_key_is_a_service_error(make):
    from dma.config import Secrets, Settings

    service, mid, bid, _ = make([])
    keyless = Service(Settings(config=service.settings.config, secrets=Secrets()))
    with pytest.raises(ObjectiveFramingFailed, match="ANTHROPIC_API_KEY"):
        keyless.frame_objective(mid, bid, "ratings")


def test_the_latest_batch_is_the_newest_registered(make):
    service, mid, bid, _ = make([])
    assert service.latest_batch(mid).batch_id == bid
    other = service.register_uploads(mid, [Upload(name="b.jsonl", data=b'{"id": "z"}\n')])
    assert service.latest_batch(mid).batch_id == other.batch_id
