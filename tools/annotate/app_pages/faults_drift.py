import json

import core
import pandas as pd
import state
import streamlit as st

from dma.evaluation.reference import DRIFT_KINDS, FAULT_CATEGORIES

st.title("Faults & drift scenarios")
draft = state.draft()
refs = state.column_refs()
tables = state.table_names()
paths = state.paths()
if not refs:
    st.warning("Define the reference design first: faults and scenarios refer to its tables.")
    st.stop()

tab = st.segmented_control("Edit", ["Faults", "Drift scenarios"], default="Faults", key="fd_tab")


def _json_or_text(text: str):
    text = text.strip()
    if text == "":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _shown(value) -> str:
    return "" if value is None else json.dumps(value, ensure_ascii=False)


# --- Faults -----------------------------------------------------------------------------------

if tab == "Faults":
    st.markdown(
        "Data-quality faults a seeded script will inject into a copy of the sample; the "
        "pipeline's quality checks should catch each. Becomes `eval/yelp/faults.yaml` "
        "(synthetic values only: never paste a real record's identifier here)."
    )
    CAT_HELP = {
        "out_of_range": "a value outside the column's valid domain (e.g. a rating above max)",
        "null_required": "a null (or missing) value in a column that must not be null",
        "duplicate_key": "two records sharing a primary-key value",
        "unparseable": "a value that cannot be converted to the column's type",
    }
    faults = draft["faults"]
    seed = st.number_input(
        "Seed for the injection script", value=int(faults["seed"]), step=1, key="f_seed"
    )
    if seed != faults["seed"]:
        faults["seed"] = int(seed)
        if state.save():
            state.done("Saved seed")
        st.rerun()
    covered = {f["category"] for f in faults["faults"]}
    st.markdown(
        " · ".join(
            f"{':material/check_circle:' if c in covered else ':material/radio_button_unchecked:'}"
            f" {c}"
            for c in FAULT_CATEGORIES
        )
    )
    with st.expander("Categories"):
        st.markdown("\n".join(f"- **{c}**: {h}" for c, h in CAT_HELP.items()))

    sel = []
    if faults["faults"]:
        ev = st.dataframe(
            pd.DataFrame(
                [
                    {
                        "id": f["id"],
                        "category": f["category"],
                        "path": f["source_path"],
                        "injection": " ".join(
                            [f["injection"]["kind"], _shown(f["injection"].get("value"))]
                        ),
                        "records": f["records"],
                        "target": f["target"],
                        "rule": f["expected_rule"],
                        "outcome": f["expected_outcome"],
                        "blocked": ", ".join(f["expected_blocked_tables"]),
                    }
                    for f in faults["faults"]
                ]
            ),
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=state.table_key("f_table"),
        )
        sel = [i for i in ev.selection.rows if i < len(faults["faults"])]
    cur = faults["faults"][sel[0]] if sel else None
    u = cur["_uid"] if cur else "new"
    c = cur or {
        "category": FAULT_CATEGORIES[0],
        "source_path": paths[0] if paths else "",
        "injection": {"kind": "set_value", "value": None},
        "records": 5,
        "target": refs[0],
        "expected_rule": "range",
        "expected_outcome": "quarantined",
        "expected_blocked_tables": [],
        "note": "",
    }
    st.subheader(f"Edit {cur['id']}" if cur else "New fault")
    with st.container(border=True):
        a1, a2 = st.columns(2)
        category = a1.selectbox(
            "Category",
            FAULT_CATEGORIES,
            key=f"f_{u}_cat",
            index=FAULT_CATEGORIES.index(c["category"]),
            help="\n".join(f"{k}: {v}" for k, v in CAT_HELP.items()),
        )
        spath = a2.selectbox(
            "Source path to perturb",
            paths,
            key=f"f_{u}_path",
            index=paths.index(c["source_path"]) if c["source_path"] in paths else 0,
        )
        state.path_stats(spath)
        kinds = ["set_value", "set_null", "remove_field", "duplicate_record"]
        b1, b2, b3 = st.columns(3)
        ikind = b1.selectbox(
            "Injection",
            kinds,
            index=kinds.index(c["injection"]["kind"]),
            key=f"f_{u}_ikind",
            help="set_value writes a value; set_null writes null; remove_field "
            "deletes the key; duplicate_record copies a whole record "
            "(same key, so a duplicate).",
        )
        ivalue = b2.text_input(
            "Value (JSON, or plain text)",
            key=f"f_{u}_ival",
            value=_shown(c["injection"].get("value")),
            disabled=ikind != "set_value",
        )
        nrec = b3.number_input("Records perturbed", 1, 500, int(c["records"]), key=f"f_{u}_n")
        d1, d2, d3 = st.columns(3)
        target = d1.selectbox(
            "Target column it lands in",
            refs,
            key=f"f_{u}_target",
            index=refs.index(c["target"]) if c["target"] in refs else 0,
        )
        rules = ["not_null", "unique", "range", "accepted_values", "regex", "parse"]
        rule = d2.selectbox(
            "Check expected to catch it",
            rules,
            key=f"f_{u}_rule",
            index=rules.index(c["expected_rule"]),
            help="parse = the parse gate or a failed transform (transform_failed)",
        )
        outcomes = ["quarantined", "deduplicated", "table_failed", "warned"]
        outcome = d3.selectbox(
            "Expected outcome",
            outcomes,
            key=f"f_{u}_out",
            index=outcomes.index(c["expected_outcome"]),
        )
        blocked = st.multiselect(
            "Tables expected blocked or failed as a result",
            tables,
            default=[t for t in c["expected_blocked_tables"] if t in tables],
            key=f"f_{u}_blocked",
        )
        note = st.text_input("Note", value=c.get("note", ""), key=f"f_{u}_note")
        s1, s2, _ = st.columns([1, 1, 4])
        if s1.button("Save fault", type="primary", icon=":material/save:", key=f"f_{u}_save"):
            entry = {
                "id": cur["id"] if cur else core.next_id("f", [f["id"] for f in faults["faults"]]),
                "category": category,
                "source_path": spath,
                "injection": {
                    "kind": ikind,
                    **({"value": _json_or_text(ivalue)} if ikind == "set_value" else {}),
                },
                "records": int(nrec),
                "target": target,
                "expected_rule": rule,
                "expected_outcome": outcome,
                "expected_blocked_tables": blocked,
                "note": note,
            }
            if cur:
                cur.update(entry)
            else:
                faults["faults"].append({"_uid": core.new_uid(), **entry})
            saved = state.save()
            state.clear(f"f_{u}_")
            state.reset_table("f_table")
            if saved:
                state.done(f"Saved {entry['id']}")
            st.rerun()
        if cur and s2.button("Delete", icon=":material/delete:", key=f"f_{u}_del"):
            faults["faults"] = [f for f in faults["faults"] if f["_uid"] != u]
            saved = state.save()
            state.clear(f"f_{u}_")
            state.reset_table("f_table")
            if saved:
                state.done(f"Deleted {cur['id']}")
            st.rerun()

# --- Drift ------------------------------------------------------------------------------------

else:
    st.markdown(
        "Perturbed batches and what the drift check should conclude (ADR-0019). Becomes "
        "`eval/yelp/drift_scenarios.yaml`."
    )
    with st.expander("Verdicts and change kinds (ADR-0019)"):
        st.markdown(
            """
- Change kinds: **added** (new path), **removed** (path gone or newly all-null), **widened**
  (int→long, long→double, all-null→any), **type_changed** (any other type change).
- A **rename candidate** is a removed and an added path of compatible type (reported only).
- Impact rules: type_changed on a used path → blocked; removed with a rename candidate →
  blocked; removed without one → blocked if it feeds a key or non-nullable column, else a
  warning; added → unmapped; widened → none if the chain accepts the wider type.
- Verdicts: **compatible**, **compatible_with_warnings**, **requires_remap**,
  **incompatible** (root entity blocked, record format changed or > 50 % parse failures).
"""
        )
    scen = draft["drift"]
    covered = {s["kind"] for s in scen}
    st.markdown(
        " · ".join(
            f"{':material/check_circle:' if k in covered else ':material/radio_button_unchecked:'}"
            f" {k}"
            for k in DRIFT_KINDS
        )
    )
    sel = []
    if scen:
        ev = st.dataframe(
            pd.DataFrame(
                [
                    {
                        "id": s["id"],
                        "kind": s["kind"],
                        "perturbation": f"{s['perturbation']['op']} {s['perturbation']['path']}"
                        + (f" → {s['perturbation']['to']}" if s["perturbation"].get("to") else ""),
                        "verdict": s["expected_verdict"],
                        "blocked": ", ".join(s["expected_blocked_tables"]),
                    }
                    for s in scen
                ]
            ),
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=state.table_key("d_table"),
        )
        sel = [i for i in ev.selection.rows if i < len(scen)]
    cur = scen[sel[0]] if sel else None
    u = cur["_uid"] if cur else "new"
    c = cur or {
        "kind": DRIFT_KINDS[0],
        "description": "",
        "perturbation": {},
        "share": 1.0,
        "expected_verdict": "compatible",
        "expected_changes": [],
        "expected_rename_candidates": [],
        "expected_blocked_tables": [],
        "note": "",
    }
    st.subheader(f"Edit {cur['id']}" if cur else "New scenario")
    OPS = {
        "added_field": "add_field",
        "renamed_field": "rename_field",
        "number_as_string": "stringify",
    }
    with st.container(border=True):
        kind = (
            st.segmented_control("Kind", list(DRIFT_KINDS), default=c["kind"], key=f"d_{u}_kind")
            or c["kind"]
        )
        description = st.text_input("Description", value=c["description"], key=f"d_{u}_desc")
        p = c["perturbation"]
        op = OPS[kind]
        e1, e2, e3 = st.columns(3)
        if op == "add_field":
            path = e1.text_input(
                "New path (not in the contract)",
                value=p.get("path", ""),
                key=f"d_{u}_path",
                help="Path notation: quote keys outside "
                "[a-z_][a-z0-9_]* in backticks, e.g. attributes.`EVCharging`",
            )
            value = e2.text_input(
                "Value written (JSON or text; synthetic)",
                value=_shown(p.get("value")),
                key=f"d_{u}_val",
            )
            to = None
        else:
            path = e1.selectbox(
                "Existing path",
                paths,
                key=f"d_{u}_path",
                index=paths.index(p["path"]) if p.get("path") in paths else 0,
            )
            state.path_stats(path)
            value = ""
            to = (
                e2.text_input("Renamed to", value=p.get("to") or "", key=f"d_{u}_to")
                if op == "rename_field"
                else None
            )
        share = e3.slider(
            "Share of records perturbed", 0.05, 1.0, float(c["share"]), 0.05, key=f"d_{u}_share"
        )
        verdicts = ["compatible", "compatible_with_warnings", "requires_remap", "incompatible"]
        verdict = st.selectbox(
            "Expected verdict",
            verdicts,
            key=f"d_{u}_verdict",
            index=verdicts.index(c["expected_verdict"]),
        )
        st.markdown("**Expected path changes**")
        changes = st.data_editor(
            pd.DataFrame(
                {
                    "path": pd.Series([x["path"] for x in c["expected_changes"]], dtype="string"),
                    "change": pd.Series(
                        [x["change"] for x in c["expected_changes"]], dtype="string"
                    ),
                }
            ),
            key=f"d_{u}_changes",
            num_rows="dynamic",
            hide_index=True,
            column_config={
                "change": st.column_config.SelectboxColumn(
                    options=["added", "removed", "widened", "type_changed"]
                )
            },
        )
        st.markdown("**Expected rename candidates**")
        renames = st.data_editor(
            pd.DataFrame(
                {
                    "removed": pd.Series(
                        [x["removed"] for x in c["expected_rename_candidates"]], dtype="string"
                    ),
                    "added": pd.Series(
                        [x["added"] for x in c["expected_rename_candidates"]], dtype="string"
                    ),
                }
            ),
            key=f"d_{u}_renames",
            num_rows="dynamic",
            hide_index=True,
        )
        blocked = st.multiselect(
            "Tables expected blocked",
            tables,
            key=f"d_{u}_blocked",
            default=[t for t in c["expected_blocked_tables"] if t in tables],
        )
        note = st.text_input("Note", value=c.get("note", ""), key=f"d_{u}_note")

        s1, s2, _ = st.columns([1, 1, 4])
        if s1.button("Save scenario", type="primary", icon=":material/save:", key=f"d_{u}_save"):
            entry = {
                "id": cur["id"] if cur else core.next_id("d", [s["id"] for s in scen]),
                "kind": kind,
                "description": description,
                "perturbation": {
                    "op": op,
                    "path": path,
                    **({"to": to} if op == "rename_field" else {}),
                    **({"value": _json_or_text(value)} if op == "add_field" else {}),
                },
                "share": float(share),
                "expected_verdict": verdict,
                "expected_changes": [
                    {"path": str(r["path"]), "change": str(r["change"])}
                    for _, r in changes.iterrows()
                    if not pd.isna(r["path"]) and not pd.isna(r["change"])
                ],
                "expected_rename_candidates": [
                    {"removed": str(r["removed"]), "added": str(r["added"])}
                    for _, r in renames.iterrows()
                    if not pd.isna(r["removed"]) and not pd.isna(r["added"])
                ],
                "expected_blocked_tables": blocked,
                "note": note,
            }
            if cur:
                cur.update(entry)
            else:
                scen.append({"_uid": core.new_uid(), **entry})
            saved = state.save()
            state.clear(f"d_{u}_")
            state.reset_table("d_table")
            if saved:
                state.done(f"Saved {entry['id']}")
            st.rerun()
        if cur and s2.button("Delete", icon=":material/delete:", key=f"d_{u}_del"):
            draft["drift"] = [x for x in scen if x["_uid"] != u]
            saved = state.save()
            state.clear(f"d_{u}_")
            state.reset_table("d_table")
            if saved:
                state.done(f"Deleted {cur['id']}")
            st.rerun()
