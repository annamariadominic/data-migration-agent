import core
import state
import streamlit as st

from dma.evaluation.freeze import FreezeError

st.title("Validate & export")
st.markdown(
    "Validates the draft against the spec and reference-suite models, checks cross-file "
    "references, data hygiene and the benchmark prerequisites, then writes every file at once "
    "with its freeze record. Nothing is written unless everything holds, and a frozen suite is "
    "replaced only by an explicit corrective freeze."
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

problems = core.export_problems(draft, built, yelp)
if problems:
    with st.expander(f":material/block: Export blocked: {len(problems)} problem(s)", expanded=True):
        st.markdown("\n".join(f"- {p}" for p in problems))
corrects, corrections = None, ()
if core.FREEZE_FILE.exists():
    st.warning(
        "A frozen suite exists. Exporting changes to it is a corrective freeze: name the commit "
        "of the freeze it corrects and say what changed and why.",
        icon=":material/lock:",
    )
    corrects = st.text_input("Corrects freeze commit").strip() or None
    text = st.text_area("What changed and why (one item per line)")
    corrections = tuple(line.strip() for line in text.splitlines() if line.strip())
if st.button("Export files", type="primary", icon=":material/upload:", disabled=bool(problems)):
    assert yelp is not None
    try:
        freeze = core.export(
            draft, built, state.loc(), yelp, corrects=corrects, corrections=corrections
        )
    except (core.ExportRefused, FreezeError) as e:
        st.error(str(e))
    else:
        st.success("Written and verified against the new freeze record.")
        st.json(freeze.model_dump(mode="json"))
