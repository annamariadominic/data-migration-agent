"""Operators: the app registry agrees with ops.py, and ops.py never raises (ADR-0004, ADR-0008)."""

from __future__ import annotations

import inspect

import pytest

from dma.runtime import ops
from dma.spec.operators import REGISTRY, Cast, Identity, NullIf, ToBoolean, Trim, chain_type


@pytest.mark.unit
def test_every_registered_operator_has_a_function_with_the_same_parameters():
    functions = {
        name: fn
        for name, fn in inspect.getmembers(ops, inspect.isfunction)
        if fn.__module__ == ops.__name__ and not name.startswith("_")
    }
    assert set(functions) == set(REGISTRY)
    for name, entry in REGISTRY.items():
        params = list(inspect.signature(functions[name]).parameters)
        assert params[0] == "col", name
        assert params[1:] == [f for f in entry.args.model_fields if f != "op"], name


@pytest.mark.unit
def test_registry_flags():
    assert {n for n, e in REGISTRY.items() if e.intentional_null} == {"null_if"}
    assert {n for n, e in REGISTRY.items() if e.lossy} == {"cast", "null_if"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("source", "calls", "expected"),
    [
        ("string", [], "string"),
        ("array<string>", [], "array<string>"),
        ("string", [Identity()], "string"),
        ("array<string>", [Identity()], "array<string>"),
        ("bigint", [NullIf(values=(0, 2.0))], "bigint"),
        ("string", [Trim(), Cast(to="double")], "double"),
        (
            "bigint",
            [Cast(to="string"), ToBoolean(true_values=("1",), false_values=("0",))],
            "boolean",
        ),
        ("string", [NullIf(values=("", "n/a")), ToBoolean()], "boolean"),
        ("double", [NullIf(values=(0, 1.5))], "double"),
    ],
)
def test_chain_types(source, calls, expected):
    assert chain_type(source, calls) == (expected, [])


@pytest.mark.unit
@pytest.mark.parametrize(
    ("source", "calls", "finding"),
    [
        ("bigint", [Trim()], "trim does not accept bigint"),
        ("bigint", [ToBoolean()], "to_boolean does not accept bigint"),
        ("struct", [Identity()], "struct"),
        ("struct", [], "struct"),
        ("string", [Cast(to="array<string>")], "cast cannot produce array<string>"),
        ("string", [NullIf(values=(1,))], "null_if values must be strings"),
        ("bigint", [NullIf(values=("x",))], "null_if values must be whole numbers"),
        ("bigint", [NullIf(values=(1.5,))], "null_if values must be whole numbers"),
        ("double", [NullIf(values=("x",))], "null_if values must be numbers"),
        ("boolean", [NullIf(values=(1,))], "null_if values must be booleans"),
    ],
)
def test_chain_type_findings(source, calls, finding):
    output, findings = chain_type(source, calls)
    assert output is None and any(finding in f for f in findings), findings


# --- ops.py semantics on Spark (null in, bad values, never raising under ANSI) ----------------


def _run(spark, values, kind, fn):
    df = spark.createDataFrame([(v,) for v in values], f"v {kind}")
    return [r[0] for r in df.select(fn(df["v"])).collect()]


@pytest.mark.spark
def test_cast_returns_null_for_a_bad_value_instead_of_raising(spark):
    assert _run(spark, ["1.5", "abc", None], "string", lambda c: ops.cast(c, "double")) == [
        1.5,
        None,
        None,
    ]


@pytest.mark.spark
def test_trim_identity_and_null_if(spark):
    assert _run(spark, ["  a ", None, "\t b\r\n"], "string", ops.trim) == ["a", None, "b"]
    assert _run(spark, ["a", None], "string", ops.identity) == ["a", None]
    assert _run(spark, ["", "n/a", "x", None], "string", lambda c: ops.null_if(c, ["", "n/a"])) == [
        None,
        None,
        "x",
        None,
    ]
    assert _run(spark, [0.0, 2.0], "double", lambda c: ops.null_if(c, [0])) == [None, 2.0]


@pytest.mark.spark
def test_to_boolean_default_and_custom_vocabularies(spark):
    values = ["True", " yes", "0", "maybe", None]
    assert _run(spark, values, "string", ops.to_boolean) == [True, True, False, None, None]
    custom = lambda c: ops.to_boolean(c, ["open"], ["closed"])  # noqa: E731
    assert _run(spark, ["Open", "closed", "true"], "string", custom) == [True, False, None]


@pytest.mark.spark
def test_an_empty_vocabulary_is_empty_not_the_default(spark):
    only_true = lambda c: ops.to_boolean(c, ["yes"], [])  # noqa: E731
    assert _run(spark, ["yes", "no", "\tYES\n"], "string", only_true) == [True, None, True]


@pytest.mark.unit
def test_every_supported_rule_kind_has_a_runtime_expression_with_allow_null():
    from dma.runtime import quality
    from dma.spec.rules import RANGE_BOUNDS, SUPPORTED

    functions = {"not_null": quality.not_null, "range": quality.in_range, "unique": quality.unique}
    assert set(functions) == SUPPORTED
    for kind, fn in functions.items():
        params = inspect.signature(fn).parameters
        assert "allow_null" in params, kind
    assert set(RANGE_BOUNDS) <= set(inspect.signature(quality.in_range).parameters)
