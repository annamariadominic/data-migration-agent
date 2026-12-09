"""A filterable record browser shared by the source and golden-record pages. Filters are
deterministic; they only narrow what you look at."""

from __future__ import annotations

import json

import core
import pandas as pd
import streamlit as st

from dma.spec.paths import SpecPath

CONDITIONS = {
    "any": "no condition",
    "missing": "key absent",
    "null": "value is null",
    "empty": "empty string, object or array",
    "present": "has a non-null value",
    "equals": "equals the text",
    "contains": "contains the text",
    "embedded": "is a string holding a JSON/Python structure",
}


def _matches(record: core.Record, path: SpecPath | None, cond: str, text: str) -> bool:
    if path is None or cond == "any":
        return True
    if record.data is None:
        return False
    values = core.values_at(record.data, path)
    if cond == "missing":
        return not values
    if cond == "null":
        return any(v is None for v in values)
    if cond == "empty":
        return any(v in ("", {}, []) for v in values)
    if cond == "present":
        return any(v is not None for v in values)
    if cond == "equals":
        return any(_text_of(v) == text for v in values)
    if cond == "contains":
        return any(text.lower() in _text_of(v).lower() for v in values)
    if cond == "embedded":
        return any(core.embedded_preview(v) is not None for v in values)
    return True


def browser(source: core.Source, paths: list[str], key: str) -> core.Record | None:
    """Filters, a table of matching records, and the selected record's detail."""
    hashes = core.hash_counts(source)
    with st.container(border=True):
        c1, c2, c3 = st.columns([2, 2, 2], vertical_alignment="bottom")
        search = c1.text_input("Raw text contains", key=f"{key}_search")
        path_text = c2.selectbox("Path", ["(none)", *paths], key=f"{key}_path")
        cond = c3.selectbox(
            "Condition on path",
            list(CONDITIONS),
            key=f"{key}_cond",
            format_func=lambda c: CONDITIONS[c],
        )
        c4, c5, c6, c7 = st.columns([2, 1, 1, 1], vertical_alignment="bottom")
        value = c4.text_input("Text (for equals / contains)", key=f"{key}_value")
        dups = c5.toggle(
            "Duplicate record hash",
            key=f"{key}_dups",
            help="Records whose canonical JSON is identical to another record's.",
        )
        errors = c6.toggle("Parse errors", key=f"{key}_errors")
        order = c7.selectbox("Sort", ["position", "longest", "shortest"], key=f"{key}_sort")
    path = SpecPath.parse(path_text) if path_text != "(none)" else None

    rows = [
        r
        for r in source.records
        if (not search or search.lower() in r.raw.lower())
        and (not dups or (r.record_hash and hashes[r.record_hash] > 1))
        and (not errors or r.parse_error is not None)
        and _matches(r, path, cond, value)
    ]
    if order != "position":
        rows.sort(key=lambda r: len(r.raw), reverse=order == "longest")
    st.caption(f"{len(rows)} of {len(source.records)} records match")
    preview_col = path_text if path is not None else None
    table = pd.DataFrame(
        {
            "position": [r.position for r in rows],
            **({preview_col: [_preview(r, path) for r in rows]} if preview_col else {}),
            "raw": [r.raw[:160] for r in rows],
            "parse error": [r.parse_error or "" for r in rows],
            "dup hash": [
                hashes.get(r.record_hash, 0) > 1 if r.record_hash else False for r in rows
            ],
        }
    )
    event = st.dataframe(
        table,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"{key}_table",
        height=260,
    )
    selected = event.selection.rows
    if not selected:
        st.info("Select a row to see the record.")
        return None
    record = rows[selected[0]]
    show_record(record, source)
    return record


def _preview(record: core.Record, path: SpecPath) -> str:
    if record.data is None:
        return ""
    values = core.values_at(record.data, path)
    if not values:
        return "(missing)"
    shown = values[0] if len(values) == 1 else values  # every value a fanned-out path holds
    return json.dumps(shown, ensure_ascii=False)[:80]


def _text_of(value: object) -> str:
    """A value as the record shows it: strings as they are, everything else as JSON
    (`true`, `null`, `4.5`), so the equals and contains filters match what is on screen."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def show_record(record: core.Record, source: core.Source) -> None:
    st.markdown(
        f"**{record.position}** of `{source.name}` · record hash "
        f"`{(record.record_hash or '—')[:16]}…`"
    )
    left, right = st.columns(2)
    with left:
        st.caption("Raw JSON")
        if record.data is not None:
            st.json(record.data, expanded=2)
        else:
            st.code(record.raw, language="json", wrap_lines=True)
            st.error(f"Parse error: {record.parse_error}")
    with right:
        if record.data is not None:
            st.caption("Leaf paths (strings holding structures shown parsed, for reading only)")
            flat = core.flatten(record.data)
            st.dataframe(
                pd.DataFrame(
                    {
                        "path": [p for p, _ in flat],
                        "value": [json.dumps(v, ensure_ascii=False) for _, v in flat],
                        "parsed": [
                            json.dumps(e, ensure_ascii=False, default=str)
                            if (e := core.embedded_preview(v)) is not None
                            else ""
                            for _, v in flat
                        ],
                    }
                ),
                hide_index=True,
                height=420,
            )
