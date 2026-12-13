"""Operators as an LLM writes them: an untyped `{op, args_json}`, validated against the
registry in code (ADR-0008, ADR-0016).

The spec's typed operator union is a discriminated union with a dozen variants; not every
provider's structured output handles that. So the LLM-facing form is an operator name plus its
arguments as a JSON object string, and this module turns it into a typed `OperatorCall`, or
into findings the stage sends back for repair. The untyped form never reaches the spec.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from dma.spec.operators import REGISTRY, OperatorCall

_CALL: TypeAdapter[OperatorCall] = TypeAdapter(OperatorCall)


class OperatorProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    op: str
    args_json: str
    """The operator's arguments as a JSON object, `{}` when it takes none."""


def operator_call(proposal: OperatorProposal) -> tuple[OperatorCall | None, list[str]]:
    """The typed call, or None with the reasons the proposal is not one."""
    if proposal.op not in REGISTRY:
        known = ", ".join(sorted(REGISTRY))
        return None, [f"unknown operator {proposal.op!r}; use one of {known}"]
    try:
        args = json.loads(proposal.args_json or "{}")
    except json.JSONDecodeError as exc:
        return None, [f"{proposal.op}: args_json is not JSON ({exc.msg})"]
    if not isinstance(args, dict):
        return None, [f"{proposal.op}: args_json must be a JSON object"]
    if "op" in args and args["op"] != proposal.op:
        return None, [f"{proposal.op}: args_json names another operator, {args['op']!r}"]
    try:
        return _CALL.validate_python({**args, "op": proposal.op}), []
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'][1:]) or 'args'}: {e['msg']}" for e in exc.errors()
        )
        return None, [f"{proposal.op}: invalid arguments ({problems})"]


def catalogue(names: Iterable[str] | None = None) -> str:
    """The registry as prompt text, one operator per line: what it does, its arguments and an
    example. Generated from the registry, so it never drifts from what the spec accepts."""
    lines = []
    for name in sorted(names if names is not None else REGISTRY):
        entry = REGISTRY[name]
        schema = entry.args.model_json_schema()
        required = set(schema.get("required", ()))
        fields = [
            f"{field} ({_schema_type(prop)}{'' if field in required else ', optional'})"
            for field, prop in schema.get("properties", {}).items()
            if field != "op"
        ]
        example = {k: v for k, v in entry.example.items() if k != "op"}
        lines.append(
            f"- {name}: {entry.catalogue} Args: {', '.join(fields) or 'none'}. "
            f"Example args_json: {json.dumps(example, ensure_ascii=False)}"
        )
    return "\n".join(lines)


def brief_catalogue() -> str:
    """The registry as one line per operator, what it does only: for L2, which designs the
    columns mapping fills and needs to know what mapping can do, not how to call it."""
    return "\n".join(f"- {name}: {REGISTRY[name].catalogue}" for name in sorted(REGISTRY))


def _schema_type(prop: dict) -> str:
    """A JSON-schema property as a short type description."""
    if "enum" in prop:
        return " | ".join(json.dumps(v) for v in prop["enum"])
    if "const" in prop:
        return json.dumps(prop["const"])
    if "anyOf" in prop:
        return " | ".join(_schema_type(p) for p in prop["anyOf"])
    kind = str(prop.get("type", "any"))
    if kind == "array":
        return f"list of {_schema_type(prop.get('items', {}))}"
    if kind == "object":
        return "object"
    return {"integer": "int", "number": "number", "boolean": "bool"}.get(kind, kind)
