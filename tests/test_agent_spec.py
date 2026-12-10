"""The agent spec's source dispositions and package findings, on the shared small design."""

from __future__ import annotations

import pytest
from design_helpers import FIELDS, frozen_design

from dma.service.agent_spec import spec_dispositions
from dma.spec.models import Mapping, Review, SourceDisposition
from dma.spec.paths import SpecPath

pytestmark = pytest.mark.unit

DESIGN, DISPOSITIONS = frozen_design()
LEAVES = [SpecPath.parse(f.path).segments for f in FIELDS if f.type not in ("struct", "array")]


def mapping(n, target, *paths, status="needs_review", unsupported=None):
    return Mapping(
        mapping_id=f"m-{n:03d}",
        target=target,
        design_version=1,
        source_paths=tuple(SpecPath.parse(p) for p in paths),
        unsupported=unsupported,
        review=Review(status=status),
    )


ALL = [
    mapping(1, "order.order_id", "order_id"),
    mapping(2, "order.customer_name", "customer.name"),
    mapping(3, "order.placed_at", "placed_at"),
    mapping(4, "order.meta_flag", "`Meta`"),
    mapping(5, "order_item.sku", "@elem.sku"),
    mapping(6, "order_item.qty", "@elem.qty"),
]


def accounting(mappings, dispositions):
    """Each leaf's coverage: `read`, or the dispositions covering it. Fails on a leaf that
    is both read and given a disposition, or given two."""
    out = spec_dispositions(DESIGN, mappings, dispositions, FIELDS)
    result = {}
    for leaf in LEAVES:
        covering = [d for d in out if leaf[: len(d.path.segments)] == d.path.segments]
        result[str(SpecPath(leaf))] = covering
    return out, result


def test_every_leaf_is_read_or_covered_once():
    out, result = accounting(ALL, DISPOSITIONS)
    assert [str(d.path) for d in out] == ["customer.tier"]
    assert all(len(c) <= 1 for c in result.values())


def test_a_blocked_mapping_covers_nothing():
    blocked = [*ALL]
    blocked[1] = mapping(2, "order.customer_name", "customer.name", status="blocked")
    out, result = accounting(blocked, DISPOSITIONS)
    (d,) = result["customer.name"]
    assert (d.status, d.reason) == ("unmapped", "only a blocked or unsupported mapping reads it")


def test_a_container_disposition_gives_way_to_a_read_leaf_under_it():
    excluded = (
        SourceDisposition(path=SpecPath.parse("customer"), status="excluded", reason="pii"),
    )
    out, result = accounting(ALL, excluded)
    assert [(str(d.path), d.status, d.reason) for d in out] == [
        ("customer.tier", "excluded", "pii")
    ]
    assert result["customer.name"] == []


def test_a_disposition_on_or_under_a_read_path_is_dropped():
    contradicting = (
        SourceDisposition(path=SpecPath.parse("order_id"), status="excluded", reason="x"),
        *DISPOSITIONS,
    )
    whole_customer = [*ALL, mapping(7, "order.customer_name", "customer")]
    out, _ = accounting(whole_customer, contradicting)
    assert out == ()


def test_the_assembled_spec_is_validated_as_a_whole():
    from pydantic import ValidationError

    from dma.agent.mapping import ColumnResult, EntityResult
    from dma.service.agent_spec import build_spec
    from dma.spec.models import DesignValidation, Source

    # model_copy skips validation: an override with no reason gets past it
    unchecked = DESIGN.model_copy(
        update={"validation": DesignValidation.model_construct(status="overridden")}
    )
    results = [
        EntityResult(
            e.name,
            tuple(
                ColumnResult(c.name, (), (), "none", None, None, (), Review(status="blocked"))
                for c in e.columns
            ),
        )
        for e in DESIGN.entities
    ]
    with pytest.raises(ValidationError, match="needs a reason"):
        build_spec(
            spec_version=1,
            parent_version=None,
            source=Source(source_id="s", contract_id="b", schema_fingerprint="f"),
            objective_ref=1,
            design=unchecked,
            results=results,
            dispositions=DISPOSITIONS,
            fields=FIELDS,
        )
