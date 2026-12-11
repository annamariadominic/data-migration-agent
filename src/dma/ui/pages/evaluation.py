"""Evaluation: the latest results of `dma eval run`, per benchmark profile (T25, ADR-0021).

Counts with their sample size, never bare percentages, and whether the LLM outputs behind
each metric were live or replayed. Failing examples stay in the data directory.
"""

import streamlit as st

from dma.ui.common import get_service

service = get_service()

st.title("Evaluation")
st.caption(
    "The agent measured against the frozen reference suite and a non-LLM name baseline. "
    "Results are counts on small samples; the evidence score is a heuristic, not a probability."
)

results = service.evaluation_results()
if not results:
    st.info(
        "No evaluation results yet. Run `dma eval run --profile fixture` (or `--profile sample` "
        "with the frozen sample in the data directory)."
    )
    st.stop()

for result in results:
    st.subheader(f"Profile: {result.profile}")
    tree = " (with uncommitted changes)" if result.dirty else ""
    prompts = ", ".join(f"{s} {v}" for s, v in sorted(result.prompt_versions.items()))
    st.markdown(
        f"Source `{result.source_file}` · commit `{result.commit}`{tree} · "
        f"{result.review_mode} mode · run {result.created_at:%Y-%m-%d %H:%M} UTC"
    )
    st.caption(f"Prompt versions: {prompts or 'none'}")
    st.dataframe(
        [
            {
                "metric": m.title,
                "result": f"{m.numerator} of {m.denominator}",
                "LLM outputs": m.llm,
                "note": m.note,
            }
            for m in result.metrics
        ],
        hide_index=True,
        width="stretch",
    )
    if result.detail:
        st.caption(f"Failing examples: `eval/results/{result.detail}` in the data directory.")
