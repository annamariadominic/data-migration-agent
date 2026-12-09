import core
import pandas as pd
import state
import streamlit as st

from dma.evaluation.reference import REQUIRED_OPS

st.title("Reference mappings")
st.markdown(
    "For 20–30 target columns of your reference design: the source path(s) that feed it and "
    "the transform class a correct chain needs, or `no_match` when nothing in the source holds "
    "it. Becomes `eval/yelp/reference_mappings.yaml`."
)

CLASS_HELP = {
    "identity": "the value is used as it is (empty chain or identity)",
    "cast": "a type conversion, e.g. string to bigint",
    "trim": "strip surrounding whitespace",
    "null_if": "turn listed sentinel values (e.g. '', 'None') into null",
    "to_boolean": "map strings such as 'True'/'False' to booleans",
    "split_to_array": "split a delimited string into an array",
    "parse_embedded": "parse a string holding JSON or a Python literal",
    "get_field": "read one field/key out of a struct or map",
    "parse_timestamp": "read a string as a timestamp with given formats",
    "map_values": "replace listed strings with values (a lookup table)",
    "regex_extract": "take a regex group out of a string",
    "coalesce": "the first non-null of several source paths",
}
CLASSES = list(REQUIRED_OPS)

draft = state.draft()
maps = draft["mappings"]
refs = state.column_refs()
if not refs:
    st.warning("Define the reference design first: mappings target its columns.")
    st.stop()

with st.expander("What the transform classes mean"):
    st.markdown("\n".join(f"- **{c}**: {CLASS_HELP[c]}" for c in CLASSES))
    st.caption(
        "A mapping is scored correct when its source path (or no_match) matches and its "
        "operator chain contains every operator the chosen classes require."
    )

labelled = {m["target"] for m in maps}
lo, hi = core.MAPPINGS_RANGE
st.progress(
    min(len(maps) / lo, 1.0),
    text=f"{len(maps)} labelled (target {lo}–{hi}) · "
    f"{len(set(refs) - labelled)} design columns without a label",
)

if maps:
    table = pd.DataFrame(
        [
            {
                "id": m["id"],
                "target": m["target"],
                "source": "no_match" if m["no_match"] else ", ".join(m["source_paths"]),
                "class": ", ".join(m["transform_class"]),
                "alternatives": len(m["alternatives"]),
                "note": m.get("note", ""),
            }
            for m in maps
        ]
    )
    event = st.dataframe(
        table,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=state.table_key("map_table"),
    )
    sel = [i for i in event.selection.rows if i < len(maps)]
else:
    sel = []

editing = maps[sel[0]] if sel else None
st.subheader(f"Edit {editing['id']}" if editing else "New label")
u = editing["_uid"] if editing else "new"
cur = editing or {
    "target": None,
    "no_match": False,
    "source_paths": [],
    "transform_class": [],
    "alternatives": [],
    "note": "",
}

with st.container(border=True):
    unlabelled_first = sorted(refs, key=lambda r: (r in labelled and r != cur["target"], r))
    stale = bool(cur["target"]) and cur["target"] not in refs
    if stale:  # the design lost this column: keep it visible, never retarget the label silently
        unlabelled_first = [cur["target"], *unlabelled_first]
        st.warning(
            f"{cur['target']} is no longer a column of the design. Choose its new target, or "
            "delete this label."
        )
    target = st.selectbox(
        "Target column",
        unlabelled_first,
        key=f"m_{u}_target",
        index=unlabelled_first.index(cur["target"]) if cur["target"] in unlabelled_first else 0,
        format_func=lambda r: (
            f"{r}  (not in the design)"
            if r not in refs
            else f"{r}  ({state.column_type(r)})"
            + ("  ✓ labelled" if r in labelled and r != cur["target"] else "")
        ),
    )
    ent = state.entity(target.split(".")[0])
    rs = ent["row_source"] if ent else {"kind": "root"}
    explode = rs.get("path") if rs["kind"] == "explode" else None
    if explode:
        st.caption(
            f"This entity explodes `{explode}`: `@elem` is the element, `@elem.x` a field of it."
        )
    no_match = st.toggle(
        "no_match: no source path holds this column", value=cur["no_match"], key=f"m_{u}_nomatch"
    )
    paths, classes = [], []
    options = core.mapping_path_options(state.paths(), explode)
    if not no_match:
        paths = st.multiselect(
            "Source path(s), in order (the chain reads the first; coalesce reads all)",
            options,
            default=[p for p in cur["source_paths"] if p in options],
            key=f"m_{u}_paths",
            accept_new_options=True,
        )
        for p in paths:
            state.path_stats(p)
        classes = st.pills(
            "Transform class(es)",
            CLASSES,
            selection_mode="multi",
            default=cur["transform_class"],
            key=f"m_{u}_classes",
        )

        st.markdown("**Acceptable alternatives** (other answers that also count as correct)")
        n_alt = st.number_input("How many", 0, 5, len(cur["alternatives"]), key=f"m_{u}_nalt")
        alts = []
        for i in range(int(n_alt)):
            old = cur["alternatives"][i] if i < len(cur["alternatives"]) else {}
            a1, a2, a3 = st.columns([2, 2, 1])
            ap = a1.multiselect(
                f"Alternative {i + 1}: paths",
                options,
                default=[p for p in old.get("source_paths", []) if p in options],
                key=f"m_{u}_alt{i}_p",
                accept_new_options=True,
            )
            ac = a2.multiselect(
                f"Alternative {i + 1}: classes",
                CLASSES,
                default=old.get("transform_class", ["identity"]),
                key=f"m_{u}_alt{i}_c",
            )
            an = a3.text_input(
                f"Alternative {i + 1}: note", value=old.get("note", ""), key=f"m_{u}_alt{i}_n"
            )
            alts.append({"source_paths": ap, "transform_class": ac, "note": an})
    else:
        alts = []
    note = st.text_input(
        "Note (your reasoning, optional)", value=cur.get("note", ""), key=f"m_{u}_note"
    )

    b1, b2, _ = st.columns([1, 1, 4])
    if b1.button("Save label", type="primary", icon=":material/save:", key=f"m_{u}_save"):
        clash = next((m for m in maps if m["target"] == target and m is not editing), None)
        if clash:
            st.error(f"{target} already has label {clash['id']}; edit that one instead.")
        else:
            record = {
                "id": editing["id"] if editing else core.next_id("rm", [m["id"] for m in maps]),
                "target": target,
                "no_match": no_match,
                "source_paths": [] if no_match else paths,
                "transform_class": [] if no_match else list(classes or []),
                "alternatives": [a for a in alts if a["source_paths"]],
                "note": note,
            }
            if editing:
                editing.update(record)
            else:
                maps.append({"_uid": core.new_uid(), **record})
            saved = state.save()
            state.clear(f"m_{u}_")
            state.reset_table("map_table")
            if saved:
                state.done(f"Saved {record['id']}")
            st.rerun()
    if editing and b2.button("Delete", icon=":material/delete:", key=f"m_{u}_del"):
        draft["mappings"] = [m for m in maps if m["_uid"] != u]
        saved = state.save()
        state.clear(f"m_{u}_")
        state.reset_table("map_table")
        if saved:
            state.done(f"Deleted {editing['id']}")
        st.rerun()
