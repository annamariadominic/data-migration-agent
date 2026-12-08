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
