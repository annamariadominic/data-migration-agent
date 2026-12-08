"""Path notation (ADR-0007): segment lists with one dotted, backtick-quoted display form."""

import pytest

from dma.spec.paths import ELEMENT, EXPLODED, SpecPath


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "segments"),
    [
        ("business_id", ("business_id",)),
        ("attributes.wifi", ("attributes", "wifi")),
        ("categories[]", ("categories", ELEMENT)),
        ("hours[].open", ("hours", ELEMENT, "open")),
        ("matrix[][]", ("matrix", ELEMENT, ELEMENT)),
        ("@elem", (EXPLODED,)),
        ("@elem.name", (EXPLODED, "name")),
        ("`check-in`.date", ("check-in", "date")),
        ("`2fa`", ("2fa",)),
        ("`Name`", ("Name",)),
        ("`with space`.`a.b`", ("with space", "a.b")),
        ("`tick``mark`", ("tick`mark",)),
        ("``", ("",)),
        ("`@elem`", ("@elem",)),
        ("`[]`[]", ("[]", ELEMENT)),
    ],
)
def test_display_string_parses_to_segments_and_back(text, segments):
    path = SpecPath.parse(text)

    assert path.segments == segments
    assert str(path) == text


@pytest.mark.unit
def test_keys_differing_only_in_case_stay_distinct():
    upper, lower = SpecPath.parse("`Name`"), SpecPath.parse("name")

    assert upper != lower
    assert str(SpecPath(("Name",))) == "`Name`"
    assert str(SpecPath(("name",))) == "name"


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "",
        ".a",
        "a.",
        "a..b",
        "a.[]",
        "[]",
        "Name",
        "a-b",
        "`unterminated",
        "a`b`",
        "a.@elem",
        "a[x]",
    ],
)
def test_malformed_display_strings_are_refused(text):
    with pytest.raises(ValueError):
        SpecPath.parse(text)


@pytest.mark.unit
def test_needless_quoting_is_accepted_and_printed_canonically():
    assert str(SpecPath.parse("`abc`.`x_1`")) == "abc.x_1"


@pytest.mark.unit
def test_a_path_built_from_a_list_is_an_immutable_hashable_value():
    path = SpecPath(["a", ELEMENT])

    assert path.segments == ("a", ELEMENT)
    assert {path: 1}[SpecPath.parse("a[]")] == 1


@pytest.mark.unit
def test_a_bare_string_is_not_mistaken_for_a_segment_list():
    with pytest.raises(TypeError, match="SpecPath.parse"):
        SpecPath("business_id")
