import json

import browse
import core
import pandas as pd
import state
import streamlit as st

from dma.spec.paths import SpecPath

ROW_STATUS = "row disposition"
"""The editor's own column for a row's disposition. It holds a space, so no entity column (a
snake_case name) can share it."""


def _with_status(cells: dict) -> dict:
    """Saved cells; ones saved before ROW_STATUS existed kept the status as `disposition`."""
    if ROW_STATUS in cells:
        return cells
    rest = dict(cells)
    return {ROW_STATUS: rest.pop("disposition", "loaded"), **rest}


st.title("Golden records")
st.markdown(
    "Pick records that exercise edge cases and write the silver rows you expect from each. "
    "The occurrence (file sha256 + `_source_position`) and record hash are captured from the "
    "production reader. Yelp records go to `<data_dir>/eval/yelp/golden_records.yaml` (never "
    "committed); fixture records to `eval/fixtures/golden_records.yaml` (committed)."
)

which = st.segmented_control(
    "Source",
    ["yelp", "fixture"],
    default="yelp",
    key="g_which",
    format_func=lambda w: "Yelp sample (10–15)" if w == "yelp" else "Synthetic fixture",
)
which = which or "yelp"
src = state.source(which)
if src is None:
    st.error("No sample found.")
    st.stop()
draft = state.draft()
records = draft["golden"][which]
entities = state.entities()
if not entities:
    st.warning("Define the reference design first: expected rows use its entities and columns.")
    st.stop()

with st.expander("How to fill expected rows", expanded=not records):
    st.markdown(
        """
- One table per silver entity. Each row is one expected silver row with its **disposition**:
  `loaded`, `quarantined`, `deduplicated` or `excluded`. Delete every row of an entity if the
  record gives none there (e.g. an explode over an empty array).
- Cells: type the expected value. `*` = don't care (not scored), `null` = an explicit null.
  Booleans `true`/`false`; arrays as JSON (`["a", "b"]`); timestamps as text; to mean the
  literal text `null` or `*`, quote it (`"null"`). A blank cell is an error.
- `case` says which edge case the record covers (your words).
"""
    )

by_pos = {r.position: r for r in src.records}
if records:
    st.subheader(f"Labelled ({len(records)})")
    labelled_tbl = pd.DataFrame(
        [
            {
                "position": r["occurrence"]["position"],
                "case": r["case"],
                "rows": sum(len(v) for v in r["expected"].values()),
                "status": "incomplete" if r.get("_problems") else "complete",
            }
            for r in records
        ]
    )
    ev = st.dataframe(
        labelled_tbl,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=state.table_key(f"g_{which}_labelled"),
    )
    rows_sel = [i for i in ev.selection.rows if i < len(records)]
    if rows_sel:
        st.session_state[f"g_{which}_pos"] = records[rows_sel[0]]["occurrence"]["position"]

pos = st.session_state.get(f"g_{which}_pos")
if pos is None:
    st.subheader("Find a record")
    picked = browse.browser(src, state.paths(), key=f"g_{which}_browse")
    if picked is not None:
        if st.button("Label this record", type="primary", icon=":material/edit:"):
            st.session_state[f"g_{which}_pos"] = picked.position
            st.rerun()
    st.stop()

if pos not in by_pos:  # a position from another source or an old session
    del st.session_state[f"g_{which}_pos"]
    st.rerun()
record = by_pos[pos]
existing = next((r for r in records if r["occurrence"]["position"] == pos), None)
st.subheader(f"Labelling {pos}" + (" (saved)" if existing else ""))
if st.button("Back to the record list", icon=":material/arrow_back:"):
    del st.session_state[f"g_{which}_pos"]
    state.reset_table(f"g_{which}_labelled")
    st.rerun()
if existing and existing.get("_problems"):
    st.warning(
        "Saved as incomplete; export lists it until these are fixed:\n\n"
        + "\n".join(f"- {p}" for p in existing["_problems"])
    )
browse.show_record(record, src)

u = f"g_{which}_{pos}"
case = st.text_input(
    "Case: the edge case this record covers",
    key=f"{u}_case",
    value=existing["case"] if existing else "",
)

DISPOSITIONS = ["loaded", "quarantined", "deduplicated", "excluded"]
edited: dict[str, pd.DataFrame] = {}
for ent in entities:
    cols = [c["name"] for c in ent["columns"]]
    rs = ent["row_source"]
    with st.container(border=True):
        st.markdown(
            f"**{ent['name']}** · "
            + ("one row per record" if rs["kind"] == "root" else f"explode `{rs.get('path')}`")
        )
        if rs["kind"] == "explode" and record.data is not None and rs.get("path"):
            vals = core.values_at(record.data, SpecPath.parse(rs["path"]))
            st.caption(
                "Source value at the explode path: "
                + (json.dumps(vals[0], ensure_ascii=False)[:300] if vals else "(missing)")
            )
        st.caption("Types: " + ", ".join(f"{c['name']} {c['type']}" for c in ent["columns"]))
        if existing and ent["name"] in existing.get("_cells", {}):
            rows = [_with_status(r) for r in existing["_cells"][ent["name"]]]
        elif existing and ent["name"] in existing["expected"]:
            rows = [
                {
                    ROW_STATUS: r["disposition"],
                    **{
                        c: core.format_cell(r["values"][c]) if c in r["values"] else ""
                        for c in cols
                    },
                }
                for r in existing["expected"][ent["name"]]
            ]
        else:
            rows = [{ROW_STATUS: "loaded", **{c: "" for c in cols}}] if rs["kind"] == "root" else []
        df = pd.DataFrame(
            {
                ROW_STATUS: pd.Series([r[ROW_STATUS] for r in rows], dtype="string"),
                **{c: pd.Series([r.get(c, "") for r in rows], dtype="string") for c in cols},
            }
        )
        df = st.session_state.get(f"{u}_work", {}).get(ent["name"], df)
        edited[ent["name"]] = st.data_editor(
            df,
            key=f"{u}_ed_{ent['name']}_{st.session_state.get(f'{u}_rev', 0)}",
            num_rows="dynamic",
            hide_index=True,
            column_config={
                ROW_STATUS: st.column_config.SelectboxColumn(
                    options=DISPOSITIONS, required=True, default="loaded", pinned=True
                )
            },
        )

b1, b2, b3, _ = st.columns([1, 1.4, 1, 3])
if b2.button("Mark blank cells as * (don't care)", icon=":material/asterisk:"):
    st.session_state[f"{u}_work"] = {
        name: df.assign(
            **{c: df[c].fillna("*").replace("", "*") for c in df.columns if c != ROW_STATUS}
        )
        for name, df in edited.items()
    }
    st.session_state[f"{u}_rev"] = st.session_state.get(f"{u}_rev", 0) + 1
    st.rerun()

if b1.button("Save record", type="primary", icon=":material/save:"):
    problems, expected, cells = [], {}, {}
    for ent in entities:
        types = {c["name"]: c["type"] for c in ent["columns"]}
        out_rows = []
        cells[ent["name"]] = [
            {k: ("" if pd.isna(v) else str(v)) for k, v in row.items()}
            for _, row in edited[ent["name"]].iterrows()
        ]
        for i, row in edited[ent["name"]].iterrows():
            values = {}
            for col, typ in types.items():
                raw = row.get(col)
                try:
                    values[col] = core.parse_cell(None if pd.isna(raw) else raw, typ)
                except core.CellError as e:
                    problems.append(f"{ent['name']} row {int(i) + 1}, {col}: {e}")
            disp = row.get(ROW_STATUS)
            out_rows.append(
                {"disposition": disp if isinstance(disp, str) else "loaded", "values": values}
            )
        expected[ent["name"]] = out_rows
    if not case.strip():
        problems.append("case: say which edge case the record covers")
    # Saved either way: cells are kept as typed, and an incomplete record is listed as such.
    entry = {
        "occurrence": {"file_sha256": src.sha256, "position": pos},
        "record_hash": record.record_hash,
        "case": case.strip(),
        "expected": expected,
        "_cells": cells,
        "_problems": problems,
    }
    if existing:
        existing.update(entry)
    else:
        records.append({"_uid": core.new_uid(), **entry})
    records.sort(key=lambda r: r["occurrence"]["position"])
    saved = state.save()
    st.session_state.pop(f"{u}_work", None)
    st.session_state[f"{u}_rev"] = st.session_state.get(f"{u}_rev", 0) + 1
    state.reset_table(f"g_{which}_labelled")
    if saved:
        state.done(
            f"Saved {pos}" + (f" as incomplete ({len(problems)} problem(s))" if problems else "")
        )
    st.rerun()

if existing and b3.button("Delete label", icon=":material/delete:"):
    draft["golden"][which] = [r for r in records if r["occurrence"]["position"] != pos]
    saved = state.save()
    del st.session_state[f"g_{which}_pos"]
    state.reset_table(f"g_{which}_labelled")
    if saved:
        state.done(f"Deleted the label of {pos}")
    st.rerun()
