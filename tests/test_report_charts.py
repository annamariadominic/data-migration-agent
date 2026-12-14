"""Report charts read what to plot from column types, never from a dataset's names."""

from __future__ import annotations

import pandas as pd
import pytest

from dma.service import report_charts as rc

pytestmark = pytest.mark.unit

FRAME = pd.DataFrame(
    {
        "region": ["n", "n", "s", "s", None],
        "open": [True, False, True, False, True],
        "items": [3, 1, 5, 2, 4],
        "avg_price": [2.0, 4.0, 1.0, 3.0, 5.0],
        "_run_id": ["r"] * 5,
    }
)


def test_dimensions_and_measures_come_from_types_and_skip_pipeline_columns():
    assert rc.columns(FRAME) == rc.Columns(("region", "open"), ("items", "avg_price"))


@pytest.mark.parametrize(
    ("name", "how"),
    [("avg_stars", "mean"), ("open_rate", "mean"), ("business_count", "sum"), ("total", "sum")],
)
def test_averages_and_rates_are_averaged_and_the_rest_summed(name, how):
    assert rc.default_aggregation(name) == how


def test_aggregate_keeps_the_top_values_and_labels_nulls():
    table = rc.aggregate(FRAME, "region", "items", "sum", top=2)
    assert table.to_dict("records") == [
        {"region": "s", "items": 7},
        {"region": "(null)", "items": 4},
    ]


def test_a_split_gives_one_column_per_value():
    table = rc.aggregate(FRAME, "region", "items", "sum", split="open")
    assert list(table.columns) == ["region", "False", "True"]
    assert table.set_index("region").loc["n"].tolist() == [1, 3]
    assert rc.split_candidates(FRAME, ["region", "open"]) == ["region", "open"]


def test_the_bar_option_has_one_series_per_value_column():
    option = rc.bar_option(
        rc.aggregate(FRAME, "region", "items", "sum", split="open"), "region", "t"
    )
    assert [s["name"] for s in option["series"]] == ["False", "True"]
    assert option["series"][0]["encode"] == {"x": "False", "y": "region"}


def test_the_summary_adds_up_the_report_and_estimates_nothing():
    from dma.service.models import TableReport

    tables = {
        "bronze": TableReport(layer="bronze", status="published", row_count=10),
        "a": TableReport(layer="silver", status="published", input=10, quarantined=1,
                         deduplicated=2, transform_failed=1, parse_errors=0),
        "b": TableReport(layer="silver", status="failed", input=30, quarantined=3),
        "g": TableReport(layer="gold", status="published"),
    }  # fmt: skip
    s = rc.summarize(tables)
    assert (s.tables, s.published, s.gold_published, s.source_records) == (4, 3, 1, 10)
    assert (s.silver_input, s.quarantined, s.deduplicated, s.failures) == (40, 4, 2, 1)
    assert s.retention == 0.9
    assert rc.summarize({}).retention is None
