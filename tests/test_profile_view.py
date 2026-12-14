"""Scalar encoding as the Source & Profile page shows it, and its link to the design."""

from __future__ import annotations

import pytest

from dma.profile.models import PathProfile, ScalarEncoding
from dma.ui import profile_view as pv

pytestmark = pytest.mark.unit


def _encoding(**shares):
    base = dict(boolean_literal=0.0, null_literal=0.0, empty=0.0, quoted=0.0, integer=0.0,
                decimal=0.0, leading_zero=0.0, fixed_width=None, beyond_exact=False,
                mixed_quoting=False)  # fmt: skip
    return ScalarEncoding(**(base | shares))


def _path(path, encoding, count=100, nulls=20):
    return PathProfile(
        path=path, type="string", all_null=False, count=count, null_count=nulls,
        null_rate=nulls / count, distinct_count=5, top_values=(), patterns=(), embedded=None,
        element_paths=(), scalar_encoding=encoding,
    )  # fmt: skip


def test_rows_show_shares_or_observed_counts_most_encoded_first():
    paths = [
        _path("flag", _encoding(boolean_literal=0.75, null_literal=0.25)),
        _path("code", _encoding(integer=0.5, leading_zero=0.4, fixed_width=5)),
        _path("name", _encoding()),  # plain text: not listed
        _path("old", None),  # profiled before ADR-0025: not listed
    ]
    shares = pv.encoding_rows(paths, counts=False)
    assert [r["path"] for r in shares] == ["flag", "code"]
    assert shares[0]["boolean literal"] == 0.75 and shares[0]["spelled as"] == "boolean literal"
    assert shares[1]["signals"] == "leading zeros on 40% of integers, fixed width 5"
    assert shares[1]["spelled as"] == "plain text"  # a tie with plain text is not a majority
    counts = pv.encoding_rows(paths, counts=True)
    assert counts[0]["boolean literal"] == 60 and counts[0]["null literal"] == 20
    assert counts[0]["non-null values"] == 80


def test_design_links_name_each_column_drawn_from_a_path():
    from types import SimpleNamespace as NS

    columns = (
        NS(name="flag", type="boolean", source_hints=("attrs.`Flag`",)),
        NS(name="flag_text", type="string", source_hints=("attrs.`Flag`",)),
        NS(name="id", type="string", source_hints=()),
    )
    design = NS(entities=(NS(name="item", columns=columns),))
    assert pv.design_links(design) == {  # type: ignore[arg-type]
        "attrs.`Flag`": ["item.flag (boolean)", "item.flag_text (string)"]
    }
