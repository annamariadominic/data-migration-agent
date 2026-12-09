"""A small nested source and a valid L2 answer for it, shared by the design tests."""

from __future__ import annotations

import copy
from dataclasses import dataclass


@dataclass(frozen=True)
class Field:
    path: str
    type: str
    all_null: bool = False


FIELDS = (
    Field("order_id", "string"),
    Field("customer", "struct"),
    Field("customer.name", "string"),
    Field("customer.tier", "string", all_null=True),
    Field("placed_at", "string"),
    Field("tags", "string"),
    Field("items", "array"),
    Field("items[]", "struct"),
    Field("items[].sku", "string"),
    Field("items[].qty", "bigint"),
    Field("`Meta`", "string"),
)


def column(name, hints, type_="string", nullable=True):
    return {
        "name": name,
        "type": type_,
        "nullable": nullable,
        "description": f"the {name}",
        "semantic_role": None,
        "expected_domain": None,
        "source_hints": list(hints),
    }


def entity(name, columns, pk, *, explode=None, pre=None, fks=(), dedup=False):
    return {
        "name": name,
        "description": f"one {name}",
        "row_source": "explode" if explode else "root",
        "explode_path": explode,
        "pre_transform": pre,
        "grain": f"one row per {name}",
        "primary_key": list(pk),
        "dedup": dedup,
        "foreign_keys": [
            {"columns": list(c), "ref_entity": r, "ref_columns": list(rc)} for c, r, rc in fks
        ],
        "columns": columns,
    }


_PROPOSAL = {
    "entities": [
        entity(
            "order",
            [
                column("order_id", ["order_id"], nullable=False),
                column("customer_name", ["customer.name"]),
                column("placed_at", ["placed_at"], "timestamp"),
                column("meta_flag", ["`Meta`"], "boolean"),
            ],
            ["order_id"],
            dedup=True,
        ),
        entity(
            "order_item",
            [
                column("order_id", ["order_id"], nullable=False),
                column("sku", ["@elem.sku"], nullable=False),
                column("qty", ["@elem.qty"], "bigint"),
            ],
            ["order_id", "sku"],
            explode="items[]",
            fks=[(["order_id"], "order", ["order_id"])],
        ),
        entity(
            "order_tag",
            [
                column("order_id", ["order_id"], nullable=False),
                column("tag", ["@elem"], nullable=False),
            ],
            ["order_id", "tag"],
            explode="tags[]",
            pre={"op": "split_to_array", "args_json": '{"delimiter": ","}'},
            fks=[(["order_id"], "order", ["order_id"])],
        ),
    ],
    "source_dispositions": [
        {"path": "customer.tier", "status": "excluded", "reason": "never holds a value"}
    ],
}


def proposal() -> dict:
    """A fresh copy of a valid answer, to plant faults in."""
    return copy.deepcopy(_PROPOSAL)


def measurements(design, **changes) -> dict:
    """What the design-validation sample_execute would measure for `design` when every check
    passes on 10 rows; `changes` replaces parts of an entity's counts, by entity name."""
    entities = {}
    for e in design.entities:
        hinted = [c for c in e.columns if c.source_hints]
        entities[e.name] = {
            "rows": 10,
            "primary_key": {"complete_rows": 10, "distinct_keys": 10},
            "types": [
                {"column": c.name, "hint": str(hint), "values": 10, "contradicted": 0}
                for c in hinted
                for hint in c.source_hints
            ],
            "foreign_keys": [
                {"name": fk.name, "child_rows": 10, "contained": 10} for fk in e.foreign_keys
            ],
        } | changes.get(e.name, {})
    return {"records": 10, "entities": entities}


def frozen_design(version: int = 1):
    """The valid answer as a frozen design and its dispositions."""
    from dma.agent.design import DesignProposal, to_design
    from dma.agent.mapping import known_paths

    design, dispositions, findings = to_design(
        DesignProposal.model_validate(proposal()), known_paths(FIELDS), version
    )
    assert design is not None and not findings, findings
    return design, dispositions


def mapped(column, paths, transform=(), confidence="high", unsupported=None):
    return {
        "column": column,
        "source_paths": list(paths),
        "transform": list(transform),
        "unsupported": unsupported,
        "rationale": f"{column} from {', '.join(paths) or 'nothing'}",
        "confidence": confidence,
        "alternatives": [],
    }


_MAPPINGS = {
    "order": [
        mapped("order_id", ["order_id"]),
        mapped("customer_name", ["customer.name"], [{"op": "trim"}]),
        mapped(
            "placed_at",
            ["placed_at"],
            [{"op": "parse_timestamp", "formats": ["yyyy-MM-dd"]}],
            "medium",
        ),
        mapped(
            "meta_flag",
            ["`Meta`"],
            [
                {"op": "parse_embedded", "format": "json", "ddl": "struct<flag:boolean>"},
                {"op": "get_field", "path": ["flag"]},
            ],
            "low",
        ),
    ],
    "order_item": [
        mapped("order_id", ["order_id"]),
        mapped("sku", ["@elem.sku"]),
        mapped("qty", ["@elem.qty"]),
    ],
    "order_tag": [mapped("order_id", ["order_id"]), mapped("tag", ["@elem"])],
}


def mapping_answer(entity: str) -> dict:
    """A valid typed L4 answer for one entity of the frozen design."""
    return {"mappings": copy.deepcopy(_MAPPINGS[entity])}


def untyped(answer: dict) -> dict:
    """The same answer with `{op, args_json}` operators."""
    import json

    out = copy.deepcopy(answer)
    for m in out["mappings"]:
        m["transform"] = [
            {"op": t["op"], "args_json": json.dumps({k: v for k, v in t.items() if k != "op"})}
            for t in m["transform"]
        ]
    return out


class ByEntityTransport:
    """L2 answers from a list; L4 answers by the entity its prompt names, so parallel L4 calls
    meet the right answer whatever order they run in."""

    def __init__(self, design, mappings):
        self.design, self.mappings, self.requests = list(design), mappings, []

    def parse(self, request):
        from dma.llm import Completion

        self.requests.append(request)
        if request.output_model.__name__ == "DesignProposal":
            answer = self.design.pop(0)
        else:
            name = request.prompt.split("Name: ", 1)[1].split("\n", 1)[0]
            answer = self.mappings[name]
        if isinstance(answer, BaseException):
            raise answer
        output = request.output_model.model_validate(answer)
        return Completion(
            output=output, resolved_model=request.model, input_tokens=1, output_tokens=1
        )
