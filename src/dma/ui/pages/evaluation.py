"""Evaluation: the latest canonical results of `dma eval run`, per benchmark profile (T25,
ADR-0021).

Counts with their sample size, never bare percentages; where the LLM outputs behind each
metric came from (live from a provider, replayed provider output, scripted); whether a result
is stale (the frozen suite or the scoring rules changed since), and whether a later attempt
failed. Failing examples stay in the data directory.
"""

import streamlit as st

from dma.ui.common import get_service

service = get_service()

st.title("Evaluation")
st.caption(
    "The agent measured against the frozen reference suite and a non-LLM name baseline. "
    "Results are counts on small samples. Structural mapping accuracy checks paths and operator "
    "names, not parameters: output correctness is in the golden-record rows. The evidence score "
    "is a heuristic, not a calibrated probability."
)


results = service.evaluation_results()
attempts = service.evaluation_attempts()
current = service.evaluation_fingerprints()
current_freeze, current_scoring = current["freeze_sha256"], current["scoring_sha256"]

for attempt in attempts:
    shown = next((r for r in results if r.profile == attempt.profile), None)
    later = shown is None or attempt.started_at > shown.started_at
    if attempt.kind == "canonical" and attempt.status != "complete" and later:
        what = "failed" if attempt.status == "failed" else "did not finish (running or interrupted)"
        st.error(
            f"The last evaluation of profile {attempt.profile} ({attempt.run_id}, "
            f"{attempt.started_at:%Y-%m-%d %H:%M} UTC) {what}"
            + (f": {attempt.error}" if attempt.error else ".")
            + (" The results below are from an earlier run." if shown else "")
        )

if not results:
    st.info(
        "No evaluation results yet (unavailable). Run `dma eval run --profile fixture` (or "
        "`--profile sample` with the frozen sample in the data directory) with provider access; "
        "scripted or custom runs are never shown here."
    )
    st.stop()

for result in results:
    st.subheader(f"Profile: {result.profile}")
    origins = {k for m in result.metrics for k, v in m.calls.items() if v}
    if result.provenance != "provider" or result.kind != "canonical":
        st.warning(
            f"Not a benchmark result: {result.kind}, LLM outputs {result.provenance}. "
            "Scripted output does not measure the agent."
        )
    elif origins == {"replayed provider"}:
        st.info("Replayed: provider answers recorded earlier, replayed from the LLM cache.")
    elif "live provider" in origins:
        st.success("Live: answers from the configured providers during this run.")
    stale = []
    if current_freeze and result.freeze_sha256 != current_freeze:
        stale.append("the frozen suite changed")
    if result.scoring_sha256 != current_scoring:
        stale.append("the scoring rules changed")
    if stale:
        st.warning(f"Stale: {' and '.join(stale)} since this run.")
    tree = " (with uncommitted changes)" if result.dirty else ""
    prompts = ", ".join(f"{s} {v}" for s, v in sorted(result.prompt_versions.items()))
    models = ", ".join(
        f"{s} {m.model}" + (f" ({', '.join(m.resolved)})" if m.resolved else "")
        for s, m in sorted(result.models.items())
    )
    st.markdown(
        f"Run `{result.run_id}` · source `{result.source_file}` · commit `{result.commit[:12]}`"
        f"{tree} · {result.review_mode} mode · {result.cache_mode} · "
        f"{result.started_at:%Y-%m-%d %H:%M} UTC"
    )
    st.caption(f"Models: {models or 'none'} · prompt versions: {prompts or 'none'}")
    st.dataframe(
        [
            {
                "metric": m.title,
                "result": m.result,
                "LLM outputs": m.llm,
                "note": "; ".join(x for x in (m.note, m.reason) if x),
            }
            for m in result.metrics
        ],
        hide_index=True,
        width="stretch",
    )
    st.caption(f"Review policy for the executed agent spec: {result.review_policy}")
    if result.detail:
        st.caption(f"Failing examples: `eval/results/{result.detail}` in the data directory.")
