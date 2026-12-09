import core
import state
import streamlit as st

st.title("Validate & export")
st.markdown(
    "Validates the draft against the spec and reference-suite models, checks cross-file "
    "references and data hygiene, then writes the files. Exporting again overwrites them; the "
    "freeze happens in git afterwards."
)

draft = state.draft()
yelp, fixture = state.yelp_source(), state.fixture_source()
built = core.build(draft, yelp, fixture)

st.subheader("Acceptance criteria")
for label, met, detail in core.progress(draft, built):
    icon = ":material/check_circle:" if met else ":material/radio_button_unchecked:"
    st.markdown(f"{icon} **{label}** · {detail}")

st.subheader("Validation")
for name, errors in (built.errors or {}).items():
    with st.expander(f":material/error: {name}: {len(errors)} problem(s)"):
        st.markdown("\n".join(f"- {e}" for e in errors))
if built.findings:
    with st.expander(
        f":material/warning: cross-file: {len(built.findings)} finding(s)", expanded=True
    ):
        st.markdown("\n".join(f"- {f}" for f in built.findings))
texts = core.committed_texts(built)
hygiene = core.hygiene_problems(texts, yelp)
if hygiene:
    st.error("Data hygiene: " + "; ".join(hygiene))
if not built.errors and not built.findings and not hygiene:
    st.success("Everything validates.")

st.subheader("Files")
rows = [
    {"file": rel, "where": "committed", "sha256": core.sha256_text(t)}
    for rel, t in sorted(texts.items())
]
if built.yelp_golden:
    rows.append(
        {
            "file": str(state.loc().yelp_golden),
            "where": "data_dir (never committed)",
            "sha256": core.sha256_text(core.dump_yaml(built.yelp_golden)),
        }
    )
st.dataframe(rows, hide_index=True)

ready = (
    yelp is not None
    and not hygiene
    and all(
        getattr(built, n) is not None
        for n in ("design", "mappings", "faults", "drift", "yelp_golden")
    )
    and not built.findings
)
if not ready:
    st.info(
        "Export unlocks once the design, mappings, faults, drift scenarios and Yelp golden "
        "records all validate with no cross-file findings or hygiene problems."
    )
if st.button("Export files", type="primary", icon=":material/upload:", disabled=not ready):
    assert yelp is not None
    freeze = core.export(built, state.loc(), yelp)
    st.success("Written. Tell Claude in the chat that the labels are ready to review and freeze.")
    st.json(freeze)
