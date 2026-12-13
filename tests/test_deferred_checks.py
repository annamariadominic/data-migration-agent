"""Deferred design checks (ADR-0025): resolved only by parse evidence, never by identity,
and acknowledged only explicitly."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from dma.config import load_config
from dma.service.deferred import deferred_checks, deferred_findings
from dma.spec.design import DesignCheck
from dma.spec.evidence import Evidence, SampleStats, Signal, Signals
from dma.spec.models import Mapping

pytestmark = pytest.mark.unit

DEFERRED = DesignCheck(
    entity="item",
    check="type_consistent",
    target="features_wifi <- features",
    status="not_assessed",
    detail="features: embedded python_literal string: its type is checked at mapping time",
)
OTHER = DesignCheck(
    entity="item",
    check="primary_key_unique",
    target="item_id",
    status="not_assessed",
    detail="no rows in the sample",
)


@pytest.fixture
def scoring(config_path):
    return load_config(config_path, env_file=None).config.scoring


def _evidence(non_null: int = 100, failed: int = 0) -> Evidence:
    missing = Signal(state="not_assessed", points=0, detail="-")
    return Evidence(
        signals=Signals(
            verifier=missing,
            signature=missing,
            competitors=missing,
            proposer=missing,
            transform=missing,
        ),  # fmt: skip
        sample=SampleStats(
            rows=100,
            non_null_inputs=non_null,
            failed=failed,
            non_null_outputs=non_null - failed,
            nulls_introduced=failed,
        ),
    )


PARSE = [
    {"op": "parse_embedded", "format": "python_literal", "ddl": "struct<wifi:boolean>"},
    {"op": "get_field", "path": ["wifi"]},
]


def _mapping(transform=(), evidence=None, review=None) -> Mapping:
    return Mapping.model_validate(
        {
            "mapping_id": "m-002",
            "target": "item.features_wifi",
            "design_version": 1,
            "source_paths": ["features"],
            "transform": list(transform),
            "evidence": None if evidence is None else evidence.model_dump(mode="json"),
            "review": review or {"status": "needs_review"},
        }
    )


def _deferred(scoring, mapping, accepted=None):
    spec = SimpleNamespace(mappings=(mapping,))
    checks = SimpleNamespace(not_assessed=(DEFERRED, OTHER))
    return deferred_checks(spec, checks, accepted or {}, scoring)  # type: ignore[arg-type]


def test_only_mapping_time_checks_are_deferred(scoring):
    (only,) = _deferred(scoring, _mapping(PARSE, _evidence()))
    assert only.column == "item.features_wifi" and only.check == "type_consistent"


def test_a_parse_that_succeeds_resolves_it(scoring):
    (check,) = _deferred(scoring, _mapping(PARSE, _evidence(100, 1)))
    assert check.status == "resolved" and "99.0% of 100" in check.detail
    assert deferred_findings((check,)) == []


def test_identity_never_resolves_it_however_clean(scoring):
    (check,) = _deferred(scoring, _mapping((), _evidence(100, 0)))
    assert check.status == "unresolved" and "identity" in check.detail
    assert deferred_findings((check,)) != []


def test_a_parse_without_evidence_is_open_and_a_poor_parse_unresolved(scoring):
    (open_,) = _deferred(scoring, _mapping(PARSE))
    assert open_.status == "open"
    (poor,) = _deferred(scoring, _mapping(PARSE, _evidence(100, 20)))
    assert poor.status == "unresolved" and "only 80.0%" in poor.detail
    assert len(deferred_findings((open_, poor))) == 2


def test_acknowledgement_is_explicit(scoring):
    raw = _deferred(scoring, _mapping(), {"item.features_wifi": "kept as sent (anna)"})
    assert raw[0].status == "unresolved"
    assert raw[0].acknowledged == "accepted raw: kept as sent (anna)"
    assert deferred_findings(raw) == []
    accepted = _deferred(
        scoring,
        _mapping(
            review={
                "status": "approved",
                "reviewer": "ana",
                "representation_accepted": "the dict is opaque on purpose",
            }
        ),
    )
    assert accepted[0].acknowledged == "accepted by ana: the dict is opaque on purpose"
    rejected = _deferred(scoring, _mapping(review={"status": "rejected", "reviewer": "ana"}))
    assert rejected[0].acknowledged == "mapping rejected by ana"
