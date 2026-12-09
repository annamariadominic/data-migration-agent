import core
import state
import streamlit as st

st.title("Reference suite annotation")
st.markdown(
    "Hand-written labels for issue #15, frozen before any prompt is tuned (ADR-0021). "
    "Nothing here proposes an answer: the tool shows the source data and its deterministic "
    "statistics, and records your decisions. A change is saved to the draft file when you "
    "press its Save or Create button (design notes and the fault seed save as you edit); "
    "anything typed but not yet saved is lost if you leave the page."
)

draft = state.draft()
built = core.build(draft, state.yelp_source(), state.fixture_source())
st.subheader("Acceptance criteria")
for label, met, detail in core.progress(draft, built):
    icon = ":material/check_circle:" if met else ":material/radio_button_unchecked:"
    st.markdown(f"{icon} **{label}** · {detail}")
st.caption(
    "The freeze commit itself (and its landing before #16's prompts are tuned) happens "
    "after export, in git."
)

st.subheader("Suggested order")
st.markdown(
    """
1. **Inspect source**: browse records, the contract (every path and its Spark type) and the
   profile (null rates, distinct counts, top values, embedded structures).
2. **Reference design**: the silver entities you consider correct, with columns, types, keys,
   grain, and gold tables.
3. **Reference mappings**: for 20–30 target columns, which source path(s) feed them and what
   kind of transform is needed, or `no_match`.
4. **Golden records**: 10–15 Yelp records chosen for edge cases, each with the silver rows you
   expect; plus a few fixture records (committed, synthetic).
5. **Faults & drift**: one fault per category at least, and the three drift scenarios.
6. **Validate & export**: checks everything against the spec models and writes the files.
"""
)

with st.expander("Terms used in this tool"):
    st.markdown(
        """
- **Silver entity**: one cleaned table. Its **row source** is `root` (one row per record) or
  `explode` (one row per element of an array at a path, optionally after a pre-transform such
  as splitting a delimited string into an array).
- **Grain**: a sentence saying what one row represents.
- **Primary key**: the column(s) that identify a row; must be non-nullable. **Dedup** keeps the
  first row per key (by source order) instead of failing the table on a duplicate.
- **Foreign key**: column(s) referencing another entity's columns.
- **Gold table**: one aggregate over a silver entity: filters, a group-by grain and measures.
- **Path notation**: `a.b` is a nested field, `a[]` an array's element, keys outside
  `[a-z_][a-z0-9_]*` are in backticks, and `@elem` is the element of the entity's own explode.
- **Transform class**: the operators a correct mapping's chain must contain. `identity` needs
  none. Several classes can be combined.
- **no_match**: the target column has no source; the correct answer is no mapping.
- **Record occurrence**: (file sha256, `_source_position` such as `L000123`). It identifies a
  record of the frozen file in any migration; captured automatically.
- **Disposition**: what happens to an expected silver row: `loaded`, `quarantined` (diverted by
  a failed parse, transform or rule), `deduplicated` (dropped for an earlier row with the same
  key) or `excluded`.
- **Drift verdicts**: `compatible`, `compatible_with_warnings`, `requires_remap`,
  `incompatible` (ADR-0019).
"""
    )
