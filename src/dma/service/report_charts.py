"""Charts for the report that work on any dataset: what to plot is read from the columns.

Dimensions are text, boolean and date columns; measures are numeric ones. Columns the
pipeline adds (`_run_id`, `_ingest_id`, ...) are neither. Nothing here knows a table's name
or a column's meaning beyond its type and, for the default aggregation, its name.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import pandas as pd

Aggregation = Literal["sum", "mean", "max", "min"]
_AVERAGE = re.compile(r"(^|_)(avg|average|mean|rate|ratio|pct|percent|share|median)(_|$)")


@dataclass(frozen=True)
class Columns:
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]


def columns(frame: pd.DataFrame) -> Columns:
    dimensions, measures = [], []
    for name in frame.columns:
        if str(name).startswith("_"):
            continue
        dtype = frame[name].dtype
        if pd.api.types.is_bool_dtype(dtype):
            dimensions.append(name)
        elif pd.api.types.is_numeric_dtype(dtype):
            measures.append(name)
        else:
            dimensions.append(name)
    return Columns(tuple(dimensions), tuple(measures))


def default_aggregation(measure: str) -> Aggregation:
    """Mean for a column whose name says it is already an average or a rate; else sum."""
    return "mean" if _AVERAGE.search(measure.lower()) else "sum"


def split_candidates(frame: pd.DataFrame, dims: Sequence[str], limit: int = 8) -> list[str]:
    """Dimensions with few enough values to colour a series by (2..limit)."""
    return [d for d in dims if 2 <= len(set(map(_label, frame[d]))) <= limit]


def aggregate(
    frame: pd.DataFrame,
    dimension: str,
    measure: str,
    how: Aggregation,
    split: str | None = None,
    top: int = 20,
) -> pd.DataFrame:
    """One row per value of `dimension` (its `top` largest by the measure overall), one
    column per value of `split` (or one `measure` column). Values are text, nulls `(null)`."""
    work = pd.DataFrame(frame.loc[:, [dimension, measure] + ([split] if split else [])])
    for name in (dimension, split):
        if name:
            work[name] = [_label(v) for v in work[name]]
    totals = work.groupby(dimension)[[measure]].agg(how)
    ranked = sorted(zip(totals.index, totals[measure], strict=True), key=lambda kv: -kv[1])
    keep = [k for k, _ in ranked[:top]]
    work = pd.DataFrame(work[work[dimension].isin(keep)])
    if split:
        table = work.pivot_table(index=dimension, columns=split, values=measure, aggfunc=how)
        table.columns = [str(c) for c in table.columns]
    else:
        table = work.groupby(dimension)[[measure]].agg(how)
    return table.reindex(keep).reset_index()


def _label(value: Any) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "(null)"
    return str(value)


def bar_option(table: pd.DataFrame, dimension: str, title: str) -> dict[str, Any]:
    """A horizontal bar chart of `aggregate`'s output: one series per value column."""
    series = [c for c in table.columns if c != dimension]
    rows = table.iloc[::-1]  # the largest bar on top
    return {
        "title": {"text": title, "left": 0, "textStyle": {"fontSize": 14}},
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"top": 0, "right": 0} if len(series) > 1 else {"show": False},
        "grid": {"left": 8, "right": 24, "top": 40, "bottom": 8, "containLabel": True},
        "xAxis": {"type": "value"},
        "yAxis": {"type": "category", "axisLabel": {"width": 200, "overflow": "truncate"}},
        "dataset": {"source": rows},
        "series": [{"type": "bar", "name": s, "encode": {"x": s, "y": dimension}} for s in series],
    }


# --- executive summary ------------------------------------------------------------------------


@dataclass(frozen=True)
class Summary:
    """Counts the report's tables already hold, added up; nothing estimated."""

    tables: int
    published: int
    gold_published: int
    source_records: int | None
    silver_input: int
    quarantined: int
    deduplicated: int
    failures: int
    """Rows that failed to parse or to transform: each is also quarantined."""

    @property
    def retention(self) -> float | None:
        """Share of silver input rows not quarantined: loaded, or a duplicate of a kept row."""
        if not self.silver_input:
            return None
        return (self.silver_input - self.quarantined) / self.silver_input


def summarize(tables: dict[str, Any]) -> Summary:
    """From `RunReport.tables` (name -> TableReport)."""
    values = list(tables.values())
    silver = [t for t in values if t.layer == "silver"]
    bronze = [t for t in values if t.layer == "bronze"]
    return Summary(
        tables=len(values),
        published=sum(t.status == "published" for t in values),
        gold_published=sum(t.layer == "gold" and t.status == "published" for t in values),
        source_records=bronze[0].row_count if len(bronze) == 1 else None,
        silver_input=sum(t.input or 0 for t in silver),
        quarantined=sum(t.quarantined or 0 for t in silver),
        deduplicated=sum(t.deduplicated or 0 for t in silver),
        failures=sum((t.parse_errors or 0) + (t.transform_failed or 0) for t in silver),
    )


Frame = pd.DataFrame  # the UI names frames through here: it never imports pandas itself


def frame(rows: Sequence[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(list(rows))


def ledger_frame(counted: Sequence[dict[str, Any]], order: Sequence[str]) -> pd.DataFrame:
    """Ledger records per table (rows) and outcome (columns), outcomes in `order` first."""
    wide = pd.DataFrame(list(counted)).pivot_table(
        index="table", columns="outcome", values="records", aggfunc="sum", fill_value=0
    )
    first = [o for o in order if o in wide.columns]
    return wide[first + [c for c in wide.columns if c not in first]].reset_index()
