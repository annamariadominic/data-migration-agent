"""Operators: the app registry agrees with ops.py, and ops.py never raises (ADR-0004, ADR-0008)."""

from __future__ import annotations

import inspect

import pytest

from dma.runtime import ops
from dma.spec.operators import (
    REGISTRY,
    Cast,
    Coalesce,
    GetField,
    HtmlUnescape,
    Identity,
    MapValues,
    NullIf,
    ParseEmbedded,
    ParseTimestamp,
    RegexExtract,
    SplitToArray,
    ToBoolean,
    Trim,
    chain_type,
)


@pytest.mark.unit
def test_every_registered_operator_has_a_function_with_the_same_parameters():
    functions = {
        name: fn
        for name, fn in inspect.getmembers(ops, inspect.isfunction)
        if fn.__module__ == ops.__name__ and not name.startswith("_")
    }
    assert set(functions) == set(REGISTRY)
    for name, entry in REGISTRY.items():
        params = inspect.signature(functions[name]).parameters
        names = list(params)
        assert names[0] == "col", name
        if entry.multi_input:  # one more column per further source path
            assert params[names[-1]].kind is inspect.Parameter.VAR_POSITIONAL, name
            names = names[:-1]
        assert names[1:] == [f for f in entry.args.model_fields if f != "op"], name


@pytest.mark.unit
def test_registry_flags():
    assert {n for n, e in REGISTRY.items() if e.intentional_null} == {"null_if", "get_field"}
    assert {n for n, e in REGISTRY.items() if e.lossy} == {
        "cast",
        "null_if",
        "parse_embedded",
        "parse_timestamp",
        "map_values",
        "regex_extract",
    }
    assert {n for n, e in REGISTRY.items() if e.multi_input} == {"coalesce"}


@pytest.mark.unit
def test_map_values_is_intentionally_null_only_without_a_default():
    entry = REGISTRY["map_values"]
    assert entry.produces_null_on_purpose(MapValues(mapping={"a": "x"}))
    assert not entry.produces_null_on_purpose(MapValues(mapping={"a": "x"}, default="other"))


PARKING = "struct<garage:boolean,street:boolean>"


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
        ("string", [SplitToArray(delimiter=",")], "array<string>"),
        (
            "string",
            [ParseEmbedded(format="python_literal", ddl="struct<garage: BOOLEAN, street:boolean>")],
            PARKING,
        ),
        ("string", [ParseEmbedded(format="python_literal", ddl="string")], "string"),
        (
            "string",
            [ParseEmbedded(format="json", ddl=PARKING), GetField(path=("garage",))],
            "boolean",
        ),
        ("struct<a:struct<`b-c`:bigint>>", [GetField(path=("a", "b-c"))], "bigint"),
        ("map<string,double>", [GetField(path=("any",))], "double"),
        ("string", [ParseTimestamp(formats=("yyyy-MM-dd",))], "timestamp"),
        ("string", [ParseTimestamp(formats=("yyyy-MM-dd'T'HH:mm:ss.SSSXXX",))], "timestamp"),
        ("string", [RegexExtract(pattern=r"(?<sku>\d+)")], "string"),
        ("string", [MapValues(mapping={"Y": True, "N": False})], "boolean"),
        ("string", [MapValues(mapping={"a": 1, "b": 2.5})], "double"),
        ("string", [MapValues(mapping={"a": "x"}, default="other")], "string"),
        ("string", [RegexExtract(pattern=r"SKU-(\d+)")], "string"),
        (["string", "string"], [Coalesce(), Trim()], "string"),
        (["bigint"], [Coalesce()], "bigint"),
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
        ("bigint", [SplitToArray(delimiter=",")], "split_to_array does not accept bigint"),
        ("string", [ParseEmbedded(format="json", ddl="struct<a:nope>")], "unknown type"),
        ("string", [ParseEmbedded(format="json", ddl="struct")], "spell out"),
        ("string", [ParseEmbedded(format="json", ddl="map<int,string>")], "string keys"),
        ("string", [ParseEmbedded(format="json", ddl="string")], "for a scalar use cast"),
        ("struct", [GetField(path=("a",))], "get_field does not accept struct"),
        (PARKING, [GetField(path=("valet",))], "valet is not a field"),
        ("string", [GetField(path=("a",))], "get_field does not accept string"),
        ("string", [MapValues(mapping={"a": 1, "b": "x"})], "must all be strings"),
        ("string", [MapValues(mapping={"a": True}, default="x")], "must all be strings"),
        ("string", [RegexExtract(pattern="(")], "does not compile"),
        ("string", [RegexExtract(pattern="(a)", group=2)], "pattern has 1 groups"),
        ("string", [RegexExtract(pattern="(?P<n>a)")], "Python-only"),
        ("string", [RegexExtract(pattern=r"(?a)(\w)")], "Python-only"),
        ("string", [RegexExtract(pattern=r"(?<n>a)\k<n>", group=2)], "pattern has 1 groups"),
        ("string", [ParseTimestamp(formats=("YYYY-MM-dd",))], "cannot parse with 'YYYY'"),
        ("string", [ParseTimestamp(formats=("yyyy-MM-dd'T",))], "unclosed quote"),
        ("string", [ParseTimestamp(formats=("yyyy dddd",))], "cannot parse with 'dddd'"),
        ("string", [ParseTimestamp(formats=("yyyy-MM-dd HH:mm:ss XXXXXX",))], "'XXXXXX'"),
        ("string", [ParseTimestamp(formats=("yyyy-MM-dd VVV",))], "'VVV'"),
        ("string", [ParseTimestamp(formats=("yyyy-MM-dd OO",))], "'OO'"),
        ("string", [RegexExtract(pattern=r"(\U00000041)")], "Java"),
        ("string", [RegexExtract(pattern=r"([\U00000041])")], "Java"),
        ("string", [RegexExtract(pattern=r"(?#note)(a)")], "Java"),
        ("string", [RegexExtract(pattern=r"(a{,3})")], "Java"),
        ("string", [RegexExtract(pattern=r"(a)?(?(1)b|c)")], "Java"),
        (["string", "string"], [Trim()], "multi-input first step"),
        (["string", "string"], [], "multi-input first step"),
        (["string", "bigint"], [Coalesce()], "must share a type"),
        ("string", [Trim(), Coalesce()], "comes first"),
        (["struct", "struct"], [Coalesce()], "coalesce does not accept struct"),
    ],
)
def test_chain_type_findings(source, calls, finding):
    output, findings = chain_type(source, calls)
    assert output is None and any(finding in f for f in findings), findings


# --- ops.py semantics on Spark (null in, bad values, never raising under ANSI) ----------------

REGEXES = [
    r"(\U00000041)",
    r"([\U00000041])",
    r"(?#note)(a)",
    r"(a{,3})",
    r"(a)?(?(1)b|c)",
    r"(\\U)",
    r"(\x41)",
    r"(a{2,3})",
    r"(?<n>a)\k<n>",
    r"(\p{L}+)\Z",
    r"([{,]a)",
]
FORMATS = [
    "yyyy-MM-dd HH:mm:ss XXXXXX",
    "yyyy-MM-dd HH:mm:ss XXXXX",
    "yyyy-MM-dd VVV",
    "yyyy-MM-dd VV",
    "yyyy-MM-dd OO",
    "yyyy-MM-dd OOOO",
    "yyyy-MM-dd HH:mm:ss.SSSSSSSSS",
    "yyyyyyy",
    "yyyy-MM-dd'T'HH:mm:ssXXX",
]


def _spark_accepts(spark, expression) -> bool:
    df = spark.createDataFrame([("x",)], "v string")
    try:
        df.select(expression(df["v"])).collect()
    except Exception:  # noqa: BLE001 - any refusal of the pattern
        return False
    return True


@pytest.mark.spark
@pytest.mark.parametrize("pattern", REGEXES)
def test_regex_checks_agree_with_spark(spark, pattern):
    accepted = not chain_type("string", [RegexExtract(pattern=pattern)])[1]
    assert accepted == _spark_accepts(spark, lambda c: ops.regex_extract(c, pattern, 1))


@pytest.mark.spark
@pytest.mark.parametrize("fmt", FORMATS)
def test_datetime_checks_agree_with_spark(spark, fmt):
    accepted = not chain_type("string", [ParseTimestamp(formats=(fmt,))])[1]
    assert accepted == _spark_accepts(spark, lambda c: ops.parse_timestamp(c, [fmt]))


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
def test_html_unescape_decodes_references_and_passes_plain_text(spark):
    values = ["Caf&eacute; &amp; Bar", "Joe&#39;s", "plain", "&bogus;", None]
    assert _run(spark, values, "string", ops.html_unescape) == [
        "Café & Bar",
        "Joe's",
        "plain",
        "&bogus;",
        None,
    ]


@pytest.mark.unit
def test_html_unescape_takes_strings_only():
    assert chain_type("string", (HtmlUnescape(),)) == ("string", [])
    kind, reasons = chain_type("bigint", (HtmlUnescape(),))
    assert kind is None and any("html_unescape does not accept bigint" in r for r in reasons)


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


@pytest.mark.spark
def test_split_to_array_trims_and_drops_empty_parts(spark):
    split = lambda c: ops.split_to_array(c, ",")  # noqa: E731
    assert _run(spark, ["Bars, Pubs ,,", "", None, "a.b"], "string", split) == [
        ["Bars", "Pubs"],
        [],
        None,
        ["a.b"],
    ]
    assert _run(spark, ["a.b.c"], "string", lambda c: ops.split_to_array(c, ".")) == [
        ["a", "b", "c"]
    ]


@pytest.mark.spark
def test_parse_embedded_python_literals_without_eval(spark):
    parking = lambda c: ops.parse_embedded(c, "python_literal", PARKING)  # noqa: E731
    values = [
        "{'garage': True, 'street': False, 'lot': True}",
        "{'garage': 'yes'}",  # does not fit the type
        "__import__('os').system('echo hi')",  # not a literal: never run
        "{'garage': None}",
        None,
        "x" * 100_001,  # over the length cap
    ]
    got = _run(spark, values, "string", parking)
    assert [r.asDict() if r is not None else None for r in got] == [
        {"garage": True, "street": False},
        None,
        None,
        {"garage": None, "street": None},
        None,
        None,
    ]
    word = lambda c: ops.parse_embedded(c, "python_literal", "string")  # noqa: E731
    assert _run(spark, ["u'free'", "'no'", "None", "free"], "string", word) == [
        "free",
        "no",
        None,
        None,
    ]


@pytest.mark.spark
def test_parse_embedded_json_is_strict(spark):
    parking = lambda c: ops.parse_embedded(c, "json", PARKING)  # noqa: E731
    got = _run(
        spark,
        ['{"garage": true}', '{"garage": true} trailing', "{bad", '{"garage": 1}', "NaN"],
        "string",
        parking,
    )
    assert [r.asDict() if r is not None else None for r in got] == [
        {"garage": True, "street": None},
        None,
        None,
        None,
        None,
    ]
    tags = lambda c: ops.parse_embedded(c, "json", "array<string>")  # noqa: E731
    assert _run(spark, ['["a", "b"]', '{"a": 1}'], "string", tags) == [["a", "b"], None]


@pytest.mark.spark
def test_unknown_keys_are_listed_not_dropped(spark):
    from dma.runtime import embedded

    keys = lambda c: embedded.unknown_keys(c, "python_literal", PARKING)  # noqa: E731
    values = ["{'garage': True, 'valet': False, 'lot': 1}", "{'garage': True}", "bad", None]
    assert _run(spark, values, "string", keys) == [["lot", "valet"], [], [], []]
    assert _run(
        spark,
        ['{"a": 1}'],
        "string",
        lambda c: embedded.unknown_keys(c, "json", "map<string,bigint>"),
    ) == [[]]


@pytest.mark.spark
def test_a_null_literal_is_an_explicit_null_not_a_failed_parse(spark):
    from dma.runtime import embedded

    values = ["None", "u'no'", "not python", None]
    seen = lambda c: embedded.without_null_literal(c, "python_literal")  # noqa: E731
    assert _run(spark, values, "string", seen) == [None, "u'no'", "not python", None]
    assert _run(
        spark, ["null", "1"], "string", lambda c: embedded.without_null_literal(c, "json")
    ) == [
        None,
        "1",
    ]


@pytest.mark.unit
def test_python_literal_reading_refuses_what_json_cannot_hold():
    from dma.runtime.embedded import canonical_json

    assert canonical_json("{'b': (1, 2), 'a': {3, 1}}", "python_literal") == (
        '{"a": [1, 3], "b": [1, 2]}'
    )
    for text in ("b'x'", "1j", "1e999", "[" * 5000, "f(1)", "1 + 1j"):
        assert canonical_json(text, "python_literal") is None, text
    assert canonical_json('{"a": NaN}', "json") is None
    assert canonical_json("{'a': 1}", "json") is None
    assert canonical_json("{1: 'x', '1': 'y'}", "python_literal") is None  # keys collide
    assert canonical_json("{1: 'x'}", "python_literal") == '{"1": "x"}'


@pytest.mark.spark
def test_get_field_reads_structs_and_maps_and_absent_keys_are_null(spark):
    df = spark.createDataFrame(
        [({"x": {"y": 1}}, {"k": "v"}), (None, {})],
        "s struct<x:struct<y:bigint>>, m map<string,string>",
    )
    rows = df.select(ops.get_field(df["s"], ["x", "y"]), ops.get_field(df["m"], ["k"])).collect()
    assert [tuple(r) for r in rows] == [(1, "v"), (None, None)]


@pytest.mark.spark
def test_parse_timestamp_tries_each_format(spark):
    from pyspark.sql import functions as F

    formats = ["yyyy-MM-dd'T'HH:mm:ssXXX", "dd/MM/yyyy"]
    parse = lambda c: F.date_format(ops.parse_timestamp(c, formats), "yyyy-MM-dd HH:mm")  # noqa: E731
    got = _run(spark, ["2026-02-17T08:00:00Z", "17/02/2026", "soon", None], "string", parse)
    assert got == ["2026-02-17 08:00", "2026-02-17 00:00", None, None]


@pytest.mark.spark
def test_map_values_maps_listed_values_and_defaults_the_rest(spark):
    status = lambda c: ops.map_values(c, {"ACTIVE": "active", "PAUSED": "paused"})  # noqa: E731
    assert _run(spark, ["ACTIVE", "PAUSED", "GONE", None], "string", status) == [
        "active",
        "paused",
        None,
        None,
    ]
    other = lambda c: ops.map_values(c, {"Y": 1}, default=0)  # noqa: E731
    assert _run(spark, ["Y", "N", None], "string", other) == [1, 0, None]


@pytest.mark.spark
@pytest.mark.parametrize(
    ("mapping", "default"),
    [
        ({"Y": 1, "N": 0}, None),
        ({"Y": 1}, 0),
        ({"Y": 1, "N": 2.5}, None),
        ({"Y": 3_000_000_000}, None),
        ({"Y": 1.5}, None),
        ({"Y": True}, False),
        ({"Y": "yes"}, None),
    ],
)
def test_map_values_produces_the_type_the_registry_declares(spark, mapping, default):
    call = MapValues(mapping=mapping, default=default)
    declared, findings = chain_type("string", [call])
    assert not findings
    df = spark.createDataFrame([("Y",)], "v string")
    produced = df.select(ops.map_values(df["v"], mapping, default).alias("o")).schema["o"]
    assert produced.dataType.simpleString() == declared


@pytest.mark.spark
def test_regex_extract_is_null_when_nothing_matches(spark):
    digits = lambda c: ops.regex_extract(c, r"SKU-(\d+)", 1)  # noqa: E731
    assert _run(spark, ["SKU-198", "sku198", None], "string", digits) == ["198", None, None]
    optional = lambda c: ops.regex_extract(c, r"SKU(-\d+)?", 1)  # noqa: E731
    assert _run(spark, ["SKU", "SKU-1"], "string", optional) == [None, "-1"]


@pytest.mark.spark
def test_coalesce_takes_the_first_non_null_input(spark):
    df = spark.createDataFrame([("a", "b"), (None, "b"), (None, None)], "x string, y string")
    rows = df.select(ops.coalesce(df["x"], df["y"])).collect()
    assert [r[0] for r in rows] == ["a", "b", None]


@pytest.mark.unit
def test_every_supported_rule_kind_has_a_runtime_expression_with_allow_null():
    from dma.runtime import quality
    from dma.spec.rules import RANGE_BOUNDS, SUPPORTED

    functions = {
        "not_null": quality.not_null,
        "range": quality.in_range,
        "accepted_values": quality.accepted_values,
        "regex": quality.matches,
        "unique": quality.unique,
    }
    assert set(functions) == SUPPORTED
    for kind, fn in functions.items():
        params = inspect.signature(fn).parameters
        assert "allow_null" in params, kind
    assert set(RANGE_BOUNDS) <= set(inspect.signature(quality.in_range).parameters)
