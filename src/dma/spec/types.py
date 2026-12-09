"""Spark type strings, read without Spark (ADR-0003: the app starts no JVM to check a spec).

Operators type-check chains on these strings. Scalars are Spark simple strings (`string`,
`bigint`, `decimal(10,2)`, ...). Containers are written in full, as Spark's DDL reads them:
`array<string>`, `map<string,bigint>`, `struct<garage:boolean,post_code:string>`. A field name
outside `[A-Za-z_][A-Za-z0-9_]*` is quoted in backticks, with a backtick inside doubled. The
contract's bare `struct` and `array` (a container whose inside is not spelled out) also parse.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SCALARS = frozenset(
    {"string", "boolean", "tinyint", "smallint", "int", "bigint", "float", "double", "date"}
    | {"timestamp"}
)
_DECIMAL = re.compile(r"decimal\(\s*(\d+)\s*,\s*(\d+)\s*\)")
_BARE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class Scalar:
    name: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class Array:
    element: SparkType | None  # None: the contract's bare `array`

    def __str__(self) -> str:
        return "array" if self.element is None else f"array<{self.element}>"


@dataclass(frozen=True)
class Map:
    key: SparkType
    value: SparkType

    def __str__(self) -> str:
        return f"map<{self.key},{self.value}>"


@dataclass(frozen=True)
class Struct:
    fields: tuple[tuple[str, SparkType], ...] | None  # None: the contract's bare `struct`

    def __str__(self) -> str:
        if self.fields is None:
            return "struct"
        return "struct<" + ",".join(f"{quote(n)}:{t}" for n, t in self.fields) + ">"

    def field(self, name: str) -> SparkType | None:
        return dict(self.fields or ()).get(name)


SparkType = Scalar | Array | Map | Struct


def quote(name: str) -> str:
    return name if _BARE_NAME.fullmatch(name) else "`" + name.replace("`", "``") + "`"


def parse_type(text: str) -> SparkType:
    """A type string as a SparkType; ValueError for one Spark would not read."""
    parser = _Parser(text)
    kind = parser.type()
    parser.skip_space()
    if parser.pos != len(text):
        raise ValueError(f"unexpected {text[parser.pos :]!r} in type {text!r}")
    return kind


def canonical(text: str) -> str:
    """The one spelling of a type string: lower-case names, no spaces."""
    return str(parse_type(text))


class _Parser:
    def __init__(self, text: str) -> None:
        self.text, self.pos = text, 0

    def skip_space(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1

    def expect(self, char: str) -> None:
        self.skip_space()
        if not self.text.startswith(char, self.pos):
            raise ValueError(f"expected {char!r} at {self.pos} in type {self.text!r}")
        self.pos += len(char)

    def peek(self, char: str) -> bool:
        self.skip_space()
        return self.text.startswith(char, self.pos)

    def word(self) -> str:
        self.skip_space()
        match = re.compile(r"[A-Za-z_][A-Za-z0-9_]*").match(self.text, self.pos)
        if match is None:
            raise ValueError(f"expected a type name at {self.pos} in type {self.text!r}")
        self.pos = match.end()
        return match.group().lower()

    def type(self) -> SparkType:
        self.skip_space()
        decimal = _DECIMAL.match(self.text.lower(), self.pos)
        if decimal:
            self.pos = decimal.end()
            precision, scale = int(decimal[1]), int(decimal[2])
            if not 1 <= precision <= 38 or scale > precision:
                raise ValueError(f"invalid decimal({precision},{scale})")
            return Scalar(f"decimal({precision},{scale})")
        name = self.word()
        if name in SCALARS:
            return Scalar(name)
        if name == "array":
            if not self.peek("<"):
                return Array(None)
            self.expect("<")
            element = self.type()
            self.expect(">")
            return Array(element)
        if name == "map":
            self.expect("<")
            key = self.type()
            self.expect(",")
            value = self.type()
            self.expect(">")
            return Map(key, value)
        if name == "struct":
            if not self.peek("<"):
                return Struct(None)
            self.expect("<")
            fields: list[tuple[str, SparkType]] = []
            while not self.peek(">"):
                if fields:
                    self.expect(",")
                field = self.field_name()
                self.expect(":")
                fields.append((field, self.type()))
            self.expect(">")
            names = [n for n, _ in fields]
            if len(set(names)) != len(names):
                raise ValueError(f"a field name repeats in type {self.text!r}")
            return Struct(tuple(fields))
        raise ValueError(f"unknown type {name!r} in {self.text!r}")

    def field_name(self) -> str:
        self.skip_space()
        if self.text.startswith("`", self.pos):
            out, pos = [], self.pos + 1
            while pos < len(self.text):
                if self.text[pos] == "`":
                    if self.text.startswith("``", pos):
                        out.append("`")
                        pos += 2
                        continue
                    self.pos = pos + 1
                    return "".join(out)
                out.append(self.text[pos])
                pos += 1
            raise ValueError(f"unclosed backtick in type {self.text!r}")
        match = _BARE_NAME.match(self.text, self.pos)
        if match is None:
            raise ValueError(f"expected a field name at {self.pos} in type {self.text!r}")
        self.pos = match.end()
        return match.group()
