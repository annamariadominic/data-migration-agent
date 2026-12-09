import core
import pandas as pd
import state
import streamlit as st
from pydantic import ValidationError

from dma.spec.gold import GoldTable, validate_gold
from dma.spec.models import Entity

st.title("Reference design")
st.markdown(
    "The silver entities and gold tables you consider correct for this source. It becomes "
    "`eval/yelp/reference_design.json` (a `TargetDesign`, `origin: reference`). Save writes the "
    "draft immediately; validation messages never block saving."
)

draft = state.draft()
design = draft["design"]

COLUMN_TYPES = [
    "string",
    "boolean",
    "tinyint",
    "smallint",
    "int",
    "bigint",
    "float",
    "double",
    "decimal(10,2)",
    "decimal(18,6)",
    "decimal(9,6)",
    "date",
    "timestamp",
    "array<string>",
    "array<bigint>",
    "array<double>",
    "array<boolean>",
]
PRE_TRANSFORMS = ["none", "split_to_array", "parse_embedded", "get_field", "cast", "trim"]


def _list(value) -> list:
    if value is None:
        return []
    try:
        return [v for v in list(value) if v not in (None, "")]
    except TypeError:
        return []


def _str(value) -> str:
    """A cell's text; empty for a blank cell (None, NaN or pandas' NA)."""
    if value is None or (not isinstance(value, list | tuple) and pd.isna(value)):
        return ""
    return str(value).strip()


notes = st.text_area(
    "Design notes (optional, committed)",
    value=design.get("notes", ""),
    key="design_notes",
    height=68,
)
if notes != design.get("notes", ""):
    design["notes"] = notes
    if state.save():
        state.done("Saved design notes")
    st.rerun()

tab = st.segmented_control(
    "Edit", ["Silver entities", "Gold tables"], default="Silver entities", key="design_tab"
)

# --- Silver entities --------------------------------------------------------------------------

if tab == "Silver entities":
    ents = design["entities"]
    labels = state.labels(ents)
    options = ["__new__", *labels]
    state.selection("ent_choice", options)
    choice = st.selectbox(
        "Entity",
        options,
        key="ent_choice",
        format_func=lambda u: "+ New entity" if u == "__new__" else labels[u],
    )
    if choice == "__new__":
        with st.form("new_entity", border=True, clear_on_submit=True):
            name = st.text_input("Name (snake_case)").strip()
            if st.form_submit_button("Create entity", icon=":material/add:"):
                problem = state.name_problem(name, [e["name"] for e in ents])
                if problem:
                    st.error(f"Not created: {problem}.")
                    st.stop()
                uid = core.new_uid()
                ents.append(
                    {
                        "_uid": uid,
                        "name": name,
                        "description": "",
                        "row_source": {"kind": "root"},
                        "grain": "",
                        "primary_key": [],
                        "foreign_keys": [],
                        "columns": [],
                    }
                )
                if state.save():
                    state.select_next("ent_choice", uid)
                    state.done(f"Created entity {name}")
                st.rerun()
        st.stop()

    ent = next(e for e in ents if e["_uid"] == choice)
    u = ent["_uid"]
    with st.container(border=True):
        c1, c2 = st.columns([1, 2])
        name = c1.text_input("Name", value=ent["name"], key=f"{u}_name")
        description = c2.text_input(
            "Description", value=ent.get("description", ""), key=f"{u}_desc"
        )
        grain = st.text_input(
            "Grain: what one row represents", value=ent.get("grain", ""), key=f"{u}_grain"
        )

        st.markdown("**Row source**")
        rs = ent["row_source"]
        kind = st.segmented_control(
            "Kind",
            ["root", "explode"],
            default=rs["kind"],
            key=f"{u}_kind",
            help="root: one row per source record. explode: one row per element of an array "
            "at a path (after an optional pre-transform that produces the array).",
        )
        explode_path, pre = None, None
        if kind == "explode":
            paths = state.paths()
            current = rs.get("path")
            explode_path = st.selectbox(
                "Path to explode",
                paths,
                key=f"{u}_xpath",
                index=paths.index(current) if current in paths else 0,
            )
            state.path_stats(explode_path)
            cur_pre = (rs.get("pre_transform") or {}).get("op", "none")
            op = st.selectbox(
                "Pre-transform (produces the array)",
                PRE_TRANSFORMS,
                key=f"{u}_preop",
                index=PRE_TRANSFORMS.index(cur_pre) if cur_pre in PRE_TRANSFORMS else 0,
                help="split_to_array: delimited string → array. parse_embedded: a string "
                "holding JSON or a Python literal, read as the given Spark type (ddl). "
                "get_field: a field of a struct/map. none: the path is already an array.",
            )
            old = rs.get("pre_transform") or {}
            if op == "split_to_array":
                pre = {
                    "op": op,
                    "delimiter": st.text_input(
                        "Delimiter", value=old.get("delimiter", ","), key=f"{u}_delim"
                    ),
                }
            elif op == "parse_embedded":
                fmt = st.segmented_control(
                    "Format",
                    ["json", "python_literal"],
                    default=old.get("format", "json"),
                    key=f"{u}_fmt",
                )
                pre = {
                    "op": op,
                    "format": fmt,
                    "ddl": st.text_input(
                        "Spark type (ddl), e.g. array<string> or map<string,string>",
                        value=old.get("ddl", ""),
                        key=f"{u}_ddl",
                    ),
                }
            elif op == "get_field":
                keys = st.text_input(
                    "Field keys, outside in, separated by /",
                    value="/".join(old.get("path", [])),
                    key=f"{u}_gf",
                )
                pre = {"op": op, "path": [k for k in keys.split("/") if k]}
            elif op == "cast":
                pre = {"op": op, "to": st.selectbox("To", COLUMN_TYPES, key=f"{u}_castto")}
            elif op == "trim":
                pre = {"op": op}

        st.markdown("**Columns**")
        st.caption(
            "Source hints are optional pointers to the paths a column comes from; they "
            "are part of the design, separate from the reference mappings."
        )
        cols = pd.DataFrame(
            {
                "name": pd.Series([c["name"] for c in ent["columns"]], dtype="string"),
                "type": pd.Series([c["type"] for c in ent["columns"]], dtype="string"),
                "nullable": pd.Series(
                    [c.get("nullable", True) for c in ent["columns"]], dtype="bool"
                ),
                "description": pd.Series(
                    [c.get("description", "") for c in ent["columns"]], dtype="string"
                ),
                "semantic_role": pd.Series(
                    [c.get("semantic_role") or "" for c in ent["columns"]], dtype="string"
                ),
                "expected_domain": pd.Series(
                    [c.get("expected_domain") or "" for c in ent["columns"]], dtype="string"
                ),
                "source_hints": pd.Series(
                    [list(c.get("source_hints", [])) for c in ent["columns"]], dtype="object"
                ),
            }
        )
        edited = st.data_editor(
            cols,
            key=f"{u}_cols",
            num_rows="dynamic",
            hide_index=True,
            column_config={
                "type": st.column_config.SelectboxColumn(
                    options=COLUMN_TYPES, required=True, default="string"
                ),
                "nullable": st.column_config.CheckboxColumn(default=True),
                "semantic_role": st.column_config.TextColumn(
                    help="Free text, e.g. identifier, measure, category, timestamp, flag"
                ),
                "expected_domain": st.column_config.TextColumn(
                    help="Free text, e.g. 1.0–5.0, two-letter code, non-negative"
                ),
                "source_hints": st.column_config.MultiselectColumn(
                    options=core.mapping_path_options(state.paths(), explode_path),
                    accept_new_options=True,
                    width="large",
                ),
            },
        )
        col_names = [n for n in edited["name"].dropna().tolist() if n]

        st.markdown("**Keys**")
        k1, k2 = st.columns(2)
        pk = k1.multiselect(
            "Primary key",
            col_names,
            key=f"{u}_pk",
            default=[c for c in ent.get("primary_key", []) if c in col_names],
        )
        has_dedup = k2.toggle(
            "Dedup on key (keep first by source order)",
            value=ent.get("dedup") is not None,
            key=f"{u}_dedup",
            help="Without dedup a duplicate primary key fails the table.",
        )
        dedup_keys = None
        if has_dedup:
            dk = k2.multiselect(
                "Dedup keys (empty = primary key)",
                col_names,
                key=f"{u}_dk",
                default=[c for c in ((ent.get("dedup") or {}).get("keys") or []) if c in col_names],
            )
            dedup_keys = dk or None

        other = [e["name"] for e in ents if e["_uid"] != u]
        fks = pd.DataFrame(
            {
                "name": pd.Series([f["name"] for f in ent.get("foreign_keys", [])], dtype="string"),
                "columns": pd.Series(
                    [list(f["columns"]) for f in ent.get("foreign_keys", [])], dtype="object"
                ),
                "ref_entity": pd.Series(
                    [f["ref_entity"] for f in ent.get("foreign_keys", [])], dtype="string"
                ),
                "ref_columns": pd.Series(
                    [list(f["ref_columns"]) for f in ent.get("foreign_keys", [])], dtype="object"
                ),
            }
        )
        all_cols = sorted({c["name"] for e in ents for c in e["columns"]} | set(col_names))
        st.caption("Foreign keys: this entity's column(s) referencing another entity's columns.")
        fk_edit = st.data_editor(
            fks,
            key=f"{u}_fks",
            num_rows="dynamic",
            hide_index=True,
            column_config={
                "columns": st.column_config.MultiselectColumn(options=col_names),
                "ref_entity": st.column_config.SelectboxColumn(options=other),
                "ref_columns": st.column_config.MultiselectColumn(options=all_cols),
            },
        )

        b1, b2, _ = st.columns([1, 1, 4])
        if b1.button("Save entity", type="primary", icon=":material/save:", key=f"{u}_save"):
            problem = state.name_problem(name.strip(), [e["name"] for e in ents if e["_uid"] != u])
            if problem:
                st.error(f"Not saved: {problem}.")
                st.stop()
            row_source = (
                {"kind": "root"}
                if kind != "explode"
                else {
                    "kind": "explode",
                    "path": explode_path,
                    **({"pre_transform": pre} if pre else {}),
                }
            )
            new_cols = []
            for _, r in edited.iterrows():
                if not _str(r["name"]):
                    continue
                col = {
                    "name": _str(r["name"]),
                    "type": _str(r["type"]) or "string",
                    "nullable": bool(r["nullable"]) if not pd.isna(r["nullable"]) else True,
                    "description": _str(r["description"]),
                    "source_hints": _list(r["source_hints"]),
                }
                for opt in ("semantic_role", "expected_domain"):
                    if _str(r[opt]):
                        col[opt] = _str(r[opt])
                new_cols.append(col)
            ent.update(
                {
                    "name": name.strip(),
                    "description": description,
                    "grain": grain,
                    "row_source": row_source,
                    "columns": new_cols,
                    "primary_key": pk,
                    "foreign_keys": [
                        {
                            "name": _str(f["name"]),
                            "columns": _list(f["columns"]),
                            "ref_entity": _str(f["ref_entity"]),
                            "ref_columns": _list(f["ref_columns"]),
                        }
                        for _, f in fk_edit.iterrows()
                        if _str(f["name"])
                    ],
                }
            )
            if has_dedup:
                ent["dedup"] = {"keys": dedup_keys, "keep": "first_by_src_ordinal"}
            else:
                ent.pop("dedup", None)
            if not state.save():
                st.rerun()
            try:
                Entity.model_validate(core.strip_uids(ent))
                state.done(f"Saved {ent['name']}; it validates.")
            except ValidationError as e:
                state.done(
                    f"Saved {ent['name']}, but it does not validate yet:\n\n"
                    + "\n".join(f"- {m}" for m in core._errors(e)),
                    kind="warning",
                )
        if b2.button("Delete entity", icon=":material/delete:", key=f"{u}_del"):
            design["entities"] = [e for e in ents if e["_uid"] != u]
            if state.save():
                state.done(f"Deleted entity {ent['name']}")
            st.rerun()

    with st.expander("All entities (summary)"):
        for e in ents:
            rs = e["row_source"]
            src = "root" if rs["kind"] == "root" else f"explode {rs.get('path')}"
            st.markdown(
                f"- **{e['name']}** ({src}) · PK {e.get('primary_key')} · "
                f"{len(e['columns'])} columns · grain: {e.get('grain') or '—'}"
            )

# --- Gold tables ------------------------------------------------------------------------------

else:
    st.caption(
        "A gold table aggregates one silver entity: optional filters (ANDed, before "
        "aggregation), a group-by grain and measures. The spec models currently accept the "
        "P0-thin vocabulary only: no join, at most one comparison filter (eq/ne/lt/le/gt/ge), "
        "and count/sum/avg. Anything beyond that will fail validation until T19 raises the tier."
    )
    golds = design["gold"]
    ent_names = [e["name"] for e in design["entities"]]
    refs = state.column_refs()
    labels = state.labels(golds)
    options = ["__new__", *labels]
    state.selection("gold_choice", options)
    choice = st.selectbox(
        "Gold table",
        options,
        key="gold_choice",
        format_func=lambda u: "+ New gold table" if u == "__new__" else labels[u],
    )
    if choice == "__new__":
        with st.form("new_gold", clear_on_submit=True):
            name = st.text_input("Name (snake_case)").strip()
            if st.form_submit_button("Create gold table", icon=":material/add:"):
                problem = state.name_problem(name, state.table_names())
                if problem:
                    st.error(f"Not created: {problem}.")
                    st.stop()
                uid = core.new_uid()
                golds.append(
                    {
                        "_uid": uid,
                        "name": name,
                        "description": "",
                        "serves_questions": [],
                        "source": ent_names[0] if ent_names else "",
                        "filters": [],
                        "group_by": [],
                        "measures": [],
                    }
                )
                if state.save():
                    state.select_next("gold_choice", uid)
                    state.done(f"Created gold table {name}")
                st.rerun()
        st.stop()

    g = next(x for x in golds if x["_uid"] == choice)
    u = g["_uid"]
    with st.container(border=True):
        c1, c2 = st.columns([1, 2])
        name = c1.text_input("Name", value=g["name"], key=f"{u}_name")
        description = c2.text_input("Description", value=g.get("description", ""), key=f"{u}_desc")
        questions = st.text_area(
            "Business questions it serves (one per line)",
            value="\n".join(g.get("serves_questions", [])),
            key=f"{u}_q",
            height=68,
        )
        source = st.selectbox(
            "Source entity",
            ent_names,
            key=f"{u}_src",
            index=ent_names.index(g["source"]) if g["source"] in ent_names else 0,
        )
        use_join = st.toggle(
            "Join a dimension entity (P0-core)", value=g.get("join") is not None, key=f"{u}_usejoin"
        )
        join = None
        if use_join:
            j = g.get("join") or {}
            j1, j2 = st.columns(2)
            to = j1.selectbox("Join to", ent_names, key=f"{u}_jto")
            rel = j2.text_input(
                "Relationship (foreign key name)",
                value=j.get("relationship_ref", ""),
                key=f"{u}_jrel",
            )
            on = st.data_editor(
                pd.DataFrame(
                    {
                        "fact_column": pd.Series([p[0] for p in j.get("on", [])], dtype="string"),
                        "dimension_column": pd.Series(
                            [p[1] for p in j.get("on", [])], dtype="string"
                        ),
                    }
                ),
                key=f"{u}_jon",
                num_rows="dynamic",
                hide_index=True,
            )
            join = {
                "to": to,
                "relationship_ref": rel,
                "on": [
                    [_str(r["fact_column"]), _str(r["dimension_column"])]
                    for _, r in on.iterrows()
                    if _str(r["fact_column"])
                ],
            }

        # Only the columns this table can read: its source, plus the joined entity if any.
        readable = {source, *([join["to"]] if join else [])}
        gold_refs = [r for r in refs if r.split(".")[0] in readable]
        st.markdown("**Filters** (value: a number, true/false, or text; `in` takes a JSON list)")
        filt = st.data_editor(
            pd.DataFrame(
                {
                    "column": pd.Series([f["column"] for f in g["filters"]], dtype="string"),
                    "op": pd.Series([f["op"] for f in g["filters"]], dtype="string"),
                    "value": pd.Series(
                        [
                            core.format_cell(f.get("value")) if f.get("value") is not None else ""
                            for f in g["filters"]
                        ],
                        dtype="string",
                    ),
                }
            ),
            key=f"{u}_filters",
            num_rows="dynamic",
            hide_index=True,
            column_config={
                "column": st.column_config.SelectboxColumn(options=gold_refs),
                "op": st.column_config.SelectboxColumn(
                    options=["eq", "ne", "lt", "le", "gt", "ge", "in", "is_null", "is_not_null"]
                ),
            },
        )
        st.markdown("**Group by** (the gold grain; empty gives one row)")
        gb = st.data_editor(
            pd.DataFrame(
                {
                    "column": pd.Series([x["column"] for x in g["group_by"]], dtype="string"),
                    "as": pd.Series([x.get("as") or "" for x in g["group_by"]], dtype="string"),
                }
            ),
            key=f"{u}_gb",
            num_rows="dynamic",
            hide_index=True,
            column_config={"column": st.column_config.SelectboxColumn(options=gold_refs)},
        )
        st.markdown("**Measures** (`count` with no column counts rows)")
        ms = st.data_editor(
            pd.DataFrame(
                {
                    "name": pd.Series([m["name"] for m in g["measures"]], dtype="string"),
                    "agg": pd.Series([m["agg"] for m in g["measures"]], dtype="string"),
                    "column": pd.Series(
                        [m.get("column") or "" for m in g["measures"]], dtype="string"
                    ),
                }
            ),
            key=f"{u}_ms",
            num_rows="dynamic",
            hide_index=True,
            column_config={
                "agg": st.column_config.SelectboxColumn(
                    options=["count", "sum", "avg", "count_distinct", "min", "max"]
                ),
                "column": st.column_config.SelectboxColumn(options=gold_refs),
            },
        )

        def _value(text: str, op: str):
            import json

            text = text.strip()
            if op in ("is_null", "is_not_null") or not text:
                return None
            try:
                v = json.loads(text)
                return v
            except ValueError:
                return text

        b1, b2, _ = st.columns([1, 1, 4])
        if b1.button("Save gold table", type="primary", icon=":material/save:", key=f"{u}_save"):
            problem = state.name_problem(
                name.strip(), [t for t in state.table_names() if t != g["name"]]
            )
            if problem:
                st.error(f"Not saved: {problem}.")
                st.stop()
            g.update(
                {
                    "name": name.strip(),
                    "description": description,
                    "source": source,
                    "serves_questions": [q.strip() for q in questions.splitlines() if q.strip()],
                    "filters": [
                        {
                            "column": _str(r["column"]),
                            "op": _str(r["op"]),
                            **(
                                {"value": v}
                                if (v := _value(_str(r["value"]), _str(r["op"]))) is not None
                                else {}
                            ),
                        }
                        for _, r in filt.iterrows()
                        if _str(r["column"])
                    ],
                    "group_by": [
                        {
                            "column": _str(r["column"]),
                            **({"as": _str(r["as"])} if _str(r["as"]) else {}),
                        }
                        for _, r in gb.iterrows()
                        if _str(r["column"])
                    ],
                    "measures": [
                        {
                            "name": _str(r["name"]),
                            "agg": _str(r["agg"]),
                            **({"column": _str(r["column"])} if _str(r["column"]) else {}),
                        }
                        for _, r in ms.iterrows()
                        if _str(r["name"])
                    ],
                }
            )
            if join:
                g["join"] = join
            else:
                g.pop("join", None)
            if not state.save():
                st.rerun()
            try:
                problems = validate_gold(GoldTable.model_validate(core.strip_uids(g)))
            except ValidationError as e:
                problems = core._errors(e)
            if problems:
                state.done(
                    f"Saved {g['name']}, but it does not validate yet:\n\n"
                    + "\n".join(f"- {p}" for p in problems),
                    kind="warning",
                )
            state.done(f"Saved {g['name']}; it validates.")
        if b2.button("Delete gold table", icon=":material/delete:", key=f"{u}_del"):
            design["gold"] = [x for x in golds if x["_uid"] != u]
            if state.save():
                state.done(f"Deleted gold table {g['name']}")
            st.rerun()
