"""The scalar-encoding facet (ADR-0025): how a string path spells scalars, with the
counter-evidence that numeric-looking strings are identifiers or codes. Synthetic values only."""

from __future__ import annotations

import pytest

from dma.profile import ContractPath, profile_records, scalar_encoding

pytestmark = pytest.mark.unit


def test_python_and_json_literals_are_classified():
    e = scalar_encoding(["True", "False", "None", "u'free'", "'no'", "true", "null", "text"])
    assert e is not None
    assert (e.boolean_literal, e.null_literal, e.quoted) == (0.375, 0.25, 0.25)
    assert e.encoded == 0.875


def test_leading_zeros_fixed_width_and_exactness_are_counter_evidence():
    barcodes = ["0012345678905", "0098765432109", "4006381333931", "0000000000017"]
    e = scalar_encoding(barcodes)
    assert e is not None
    assert e.integer == 1.0
    assert e.leading_zero == 0.75
    assert e.fixed_width == 13
    assert not e.beyond_exact
    assert scalar_encoding(["90071992547409930"]).beyond_exact  # type: ignore[union-attr]


def test_postal_codes_keep_their_leading_zero_evidence():
    e = scalar_encoding(["02134", "10001", "00501", "94103"])
    assert e is not None and e.leading_zero == 0.5 and e.fixed_width == 5


def test_decimals_and_plain_text_are_told_apart():
    e = scalar_encoding(["1.5", "-2e3", ".25", "abc", "1-2", ""])
    assert e is not None
    assert e.decimal == pytest.approx(0.5)
    assert e.empty == pytest.approx(0.1667)
    assert e.integer == 0.0 and e.leading_zero == 0.0


def test_a_value_both_quoted_and_bare_is_mixed_quoting():
    assert scalar_encoding(["u'casual'", "casual", "'formal'"]).mixed_quoting  # type: ignore[union-attr]
    assert not scalar_encoding(["u'casual'", "'formal'"]).mixed_quoting  # type: ignore[union-attr]


def test_a_quoted_string_is_never_evaluated_beyond_a_literal():
    e = scalar_encoding(["'__import__(\"os\")'", "__import__('os')"])
    assert e is not None and e.quoted == 0.5  # the first is a string literal; the second plain


def test_no_strings_no_encoding_and_non_string_paths_have_none():
    assert scalar_encoding([]) is None
    profile = profile_records(
        [{"n": 1, "s": "True"}, {"n": 2, "s": "False"}],
        [ContractPath("n", "bigint", False), ContractPath("s", "string", False)],
    )
    n, s = profile.paths
    assert n.scalar_encoding is None
    assert s.scalar_encoding is not None and s.scalar_encoding.boolean_literal == 1.0


def test_the_summary_shows_encoding_only_when_most_values_are_encoded():
    profile = profile_records(
        [
            {"flag": "True", "code": "007", "name": "Ann"},
            {"flag": "None", "code": "042", "name": "Bo"},
        ],
        [ContractPath(p, "string", False) for p in ("flag", "code", "name")],
    )
    flag, code, name = profile.lines()
    assert "encodes boolean 50%, null-literal 50%" in flag
    assert "encodes integer 100%, leading zeros 100%, fixed width 3" in code
    assert "encodes" not in name
