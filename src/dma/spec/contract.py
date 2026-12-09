"""A source contract's paths as Spark types, read without Spark (ADR-0003, ADR-0007).

Shared by the static design validator, execution readiness and drift: what type a path has,
whether an entity's explode reaches an array, and what an `@elem` path reads.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from dma.spec.models import Entity, ExplodeRowSource
from dma.spec.operators import chain_type
from dma.spec.paths import ELEMENT, EXPLODED, Segment, SpecPath
from dma.spec.types import Array, Scalar, SparkType, Struct, parse_type


class ContractPath(Protocol):
    """One field of a source contract: its display path and Spark type string."""

    @property
    def path(self) -> str: ...

    @property
    def type(self) -> str: ...


class ContractTypes:
    """The contract's paths as Spark type strings, containers spelled out from their
    children: `struct<a:string,b:bigint>`, `array<string>`."""

    def __init__(self, fields: Iterable[ContractPath]) -> None:
        self.flat: dict[tuple[Segment, ...], str] = {}
        for field in fields:
            try:
                self.flat[SpecPath.parse(field.path).segments] = field.type
            except ValueError:
                continue  # an unreadable contract path names nothing a spec can reach

    def at(self, segments: tuple[Segment, ...]) -> SparkType | None:
        kind = self.flat.get(segments)
        if kind is None:
            return None
        if kind == "struct":
            children = [
                (s[-1], self.at(s))
                for s in self.flat
                if len(s) == len(segments) + 1 and s[:-1] == segments and isinstance(s[-1], str)
            ]
            return Struct(tuple((str(name), t) for name, t in sorted(children) if t is not None))
        if kind == "array":
            element = self.at((*segments, ELEMENT))
            return Array(element)
        try:
            return parse_type(kind)
        except ValueError:
            return Scalar(kind)

    def explode_findings(self, entity: Entity) -> list[str]:
        source = entity.row_source
        assert isinstance(source, ExplodeRowSource)
        path = source.path
        if path.segments[-1] is not ELEMENT:
            return [f"the explode path {path} must end in [] (the element it explodes)"]
        if ELEMENT in path.segments[:-1]:
            return [f"{path} explodes an array inside an array; nested explodes come later"]
        _, problem = self._element(entity)
        return [problem] if problem else []

    def _element(self, entity: Entity) -> tuple[SparkType | None, str | None]:
        """The type of an exploded entity's element (`@elem`), or why there is none."""
        source = entity.row_source
        assert isinstance(source, ExplodeRowSource)
        if source.path.segments[-1] is not ELEMENT:
            return None, f"the explode path {source.path} must end in []"
        array_path = SpecPath(source.path.segments[:-1])
        kind = self.at(array_path.segments)
        if kind is None:
            return None, f"the explode path {array_path} is not in the contract"
        if source.pre_transform is not None:
            output, findings = chain_type(str(kind), [source.pre_transform])
            if output is None:
                return None, f"pre-transform: {'; '.join(findings)}"
            kind = parse_type(output)
        if not isinstance(kind, Array):
            return None, f"{array_path} is {kind}, not an array to explode"
        if kind.element is None:
            return None, f"the contract does not say what {array_path} holds"
        return kind.element, None

    def path_type(self, path: SpecPath, entity: Entity) -> tuple[str, str | None]:
        """A mapping source path's type, or why it cannot be read for `entity`'s rows."""
        if ELEMENT in path.segments:
            return "", f"{path} reaches into an array; explode it as an entity and use @elem"
        if path.segments[0] is not EXPLODED:
            kind = self.at(path.segments)
            if kind is None:
                return "", f"source path {path} is not in the contract"
            return str(kind), None
        if not isinstance(entity.row_source, ExplodeRowSource):
            return "", f"{path} reads an exploded element, but {entity.name} is not exploded"
        kind, problem = self._element(entity)
        if kind is None:
            return "", problem or f"{path} has no element to read"
        for key in path.segments[1:]:
            if not isinstance(kind, Struct) or kind.fields is None:
                return "", f"{path}: {kind} has no field {key}"
            found = kind.field(str(key))
            if found is None:
                return "", f"{path}: {key} is not a field of the element"
            kind = found
        return str(kind), None
