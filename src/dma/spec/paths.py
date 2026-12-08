"""One path notation for the contract, profiler, spec, codegen and drift (ADR-0007).

A path is a tuple of segments from the record root. A segment is a field key (any string),
`ELEMENT` (an array's element) or `EXPLODED` (the element of the entity's own explode, first
segment only). The display form joins keys with dots, writes `ELEMENT` as `[]` after its parent
and `EXPLODED` as `@elem`. A key outside `[a-z_][a-z0-9_]*` is quoted in backticks, with a
backtick inside doubled, so keys differing only in case, digits or punctuation stay distinct.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Any

from pydantic import AfterValidator, GetCoreSchemaHandler
from pydantic_core import core_schema


class Marker(Enum):
    ELEMENT = "[]"
    EXPLODED = "@elem"


ELEMENT = Marker.ELEMENT
EXPLODED = Marker.EXPLODED

Segment = str | Marker

_BARE_KEY = re.compile(r"[a-z_][a-z0-9_]*")


@dataclass(frozen=True)
class SpecPath:
    segments: tuple[Segment, ...]

    def __post_init__(self) -> None:
        if isinstance(self.segments, str):
            raise TypeError("SpecPath takes a sequence of segments; use SpecPath.parse for text")
        object.__setattr__(self, "segments", tuple(self.segments))
        if not self.segments:
            raise ValueError("a path needs at least one segment")
        first = self.segments[0]
        if first is ELEMENT:
            raise ValueError("a path cannot start with an array element")
        if EXPLODED in self.segments[1:]:
            raise ValueError("@elem may only be the first segment")
        for seg in self.segments:
            if not isinstance(seg, str | Marker):
                raise ValueError(f"invalid path segment {seg!r}")

    @classmethod
    def parse(cls, text: str) -> SpecPath:
        return cls(_Parser(text).parse())

    def __str__(self) -> str:
        out: list[str] = []
        for seg in self.segments:
            if seg is ELEMENT:
                out.append(ELEMENT.value)
                continue
            if out:
                out.append(".")
            out.append(seg.value if isinstance(seg, Marker) else _display_key(seg))
        return "".join(out)

    def __repr__(self) -> str:
        return f"SpecPath({str(self)!r})"

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[Any], handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        from_str = core_schema.no_info_after_validator_function(cls.parse, core_schema.str_schema())
        return core_schema.json_or_python_schema(
            json_schema=from_str,
            python_schema=core_schema.union_schema([core_schema.is_instance_schema(cls), from_str]),
            serialization=core_schema.plain_serializer_function_ser_schema(str),
        )


def _from_record_root(path: SpecPath) -> SpecPath:
    if path.segments[0] is EXPLODED:
        raise ValueError(f"{path}: @elem has no meaning here; write the path from the record root")
    return path


RootPath = Annotated[SpecPath, AfterValidator(_from_record_root)]
"""A path that must start at the record root, such as an explode target or a disposition."""


def from_record_root(path: SpecPath, explode: SpecPath | None) -> SpecPath:
    """A mapping path from the record root: `@elem.x` on an entity exploding `items[]` is
    `items[].x`, the form the contract uses. Other paths are returned unchanged."""
    if path.segments[0] is EXPLODED and explode is not None:
        return SpecPath(explode.segments + path.segments[1:])
    return path


def _display_key(key: str) -> str:
    if _BARE_KEY.fullmatch(key):
        return key
    return "`" + key.replace("`", "``") + "`"


class _Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def fail(self, why: str) -> ValueError:
        return ValueError(f"invalid path {self.text!r} at position {self.pos}: {why}")

    def parse(self) -> tuple[Segment, ...]:
        segments: list[Segment] = []
        while True:
            segments.append(self.segment(first=not segments))
            while self.text.startswith(ELEMENT.value, self.pos):
                segments.append(ELEMENT)
                self.pos += len(ELEMENT.value)
            if self.pos == len(self.text):
                return tuple(segments)
            if self.text[self.pos] != ".":
                raise self.fail("expected '.', '[]' or the end")
            self.pos += 1

    def segment(self, first: bool) -> Segment:
        if self.text.startswith("`", self.pos):
            return self.quoted()
        if first and self.text.startswith(EXPLODED.value, self.pos):
            self.pos += len(EXPLODED.value)
            return EXPLODED
        match = _BARE_KEY.match(self.text, self.pos)
        if match is None:
            raise self.fail("expected a key; quote keys outside [a-z_][a-z0-9_]* in backticks")
        self.pos = match.end()
        return match.group()

    def quoted(self) -> str:
        self.pos += 1
        chars: list[str] = []
        while self.pos < len(self.text):
            char = self.text[self.pos]
            if char == "`":
                if self.text.startswith("``", self.pos):
                    chars.append("`")
                    self.pos += 2
                    continue
                self.pos += 1
                return "".join(chars)
            chars.append(char)
            self.pos += 1
        raise self.fail("unterminated backtick")
