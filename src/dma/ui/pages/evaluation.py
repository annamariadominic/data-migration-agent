"""Evaluation: the latest canonical results of `dma eval run`, per benchmark profile (T25,
ADR-0021).

Counts with their sample size, never bare percentages; where the LLM outputs behind each
metric came from (live from a provider, replayed provider output, scripted); whether a result
is stale (the frozen suite or the scoring rules changed since), and whether a later attempt
failed. Failing examples stay in the data directory.
"""

import streamlit as st

from dma.service.models import EvaluationResults, Metric
from dma.ui.common import get_service

service = get_service()

st.title("Evaluation")
st.info(
    "These are labelled development benchmarks: the agent measured against a small, frozen "
    "reference suite with hand-checked answers, to compare versions of the agent. They are "
    "not an accuracy measurement of any individual migration, whose quality is shown by its "
    "own evidence, review and run report.",
    title="Development benchmarks, not migration accuracy",
    icon=":material/science:",
)
st.caption(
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

archive = service.evaluation_archive()


def _share(m: Metric) -> float | None:
    if m.status != "measured" or m.denominator == 0:
        return None
    return m.numerator / m.denominator


def _delta(now: Metric, before: Metric | None) -> str | None:
    """The change in the count, said in counts: never a bare percentage."""
    if before is None or _share(now) is None or _share(before) is None:
        return None
    if now.denominator != before.denominator:
        return f"was {before.numerator} of {before.denominator}"
    change = now.numerator - before.numerator
    return f"{change:+d} vs {before.numerator} of {before.denominator}" if change else "unchanged"


tabs = st.tabs([f"Profile: {r.profile}" for r in results])
for tab, result in zip(tabs, results, strict=True):
    with tab:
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
            st.warning(
                f"Stale: {' and '.join(stale)} since this run. Its counts describe the suite and "
                "rules it ran with; rerun `dma eval run` to measure the current ones.",
                icon=":material/history:",
            )
        tree = " (with uncommitted changes)" if result.dirty else ""
        st.markdown(
            f"Run `{result.run_id}` · source `{result.source_file}` · commit "
            f"`{result.commit[:12]}`{tree} · {result.review_mode} mode · {result.cache_mode} · "
            f"{result.started_at:%Y-%m-%d %H:%M} UTC"
        )

        # --- before and after: only a result on the same frozen inputs and rules -----------
        earlier = [
            (label, r)
            for label, r in archive
            if r.profile == result.profile and r.run_id != result.run_id
        ]
        comparable = [
            (label, r) for label, r in earlier if not service.why_not_comparable(result, r)
        ]
        before: EvaluationResults | None = None
        if comparable:
            labels = [label for label, _ in comparable]
            picked = st.selectbox(
                "Compare with",
                [None, *labels],
                index=1,
                key=f"eval_compare:{result.profile}",
                format_func=lambda x: "nothing" if x is None else x,
                help="Only results on the same frozen suite, sample, golden records, scoring "
                "rules and review mode are offered.",
            )
            before = next((r for label, r in comparable if label == picked), None)
        not_offered = [(label, r) for label, r in earlier if service.why_not_comparable(result, r)]
        if not_offered:
            with st.expander(f"{len(not_offered)} earlier result(s) not comparable"):
                st.dataframe(
                    [
                        {
                            "result": label,
                            "run": r.run_id,
                            "why not": "; ".join(service.why_not_comparable(result, r)),
                        }
                        for label, r in not_offered
                    ],
                    hide_index=True,
                    alt="Earlier results that cannot be compared with this one, and why",
                )
        previous = {m.id: m for m in before.metrics} if before is not None else {}

        measured = [m for m in result.metrics if m.status == "measured" and m.denominator]
        headline = measured[:4]
        if headline:
            for column, m in zip(st.columns(len(headline)), headline, strict=True):
                with column:
                    delta = _delta(m, previous.get(m.id))
                    moved = delta is not None and " vs " in delta
                    st.metric(
                        m.title,
                        f"{m.numerator} of {m.denominator}",
                        delta=delta,
                        # a direction only for a change in count: its text carries the sign
                        delta_color="normal" if moved else "off",
                        delta_arrow="auto" if moved else "off",
                        border=True,
                        height="stretch",
                    )
        st.dataframe(
            [
                {
                    "metric": m.title,
                    "result": m.result,
                    "share": _share(m),
                    **(
                        {"before": previous[m.id].result if m.id in previous else "-"}
                        if before is not None
                        else {}
                    ),
                    "LLM outputs": m.llm,
                    "note": "; ".join(x for x in (m.note, m.reason) if x),
                }
                for m in result.metrics
            ],
            hide_index=True,
            width="stretch",
            key=f"eval_metrics:{result.profile}",
            column_config={
                "share": st.column_config.ProgressColumn(
                    "share", format="percent", min_value=0.0, max_value=1.0
                )
            },
            alt="Benchmark metrics as counts, with the compared result's values",
        )
        prompts = ", ".join(f"{s} {v}" for s, v in sorted(result.prompt_versions.items()))
        models = ", ".join(
            f"{s} {m.model}" + (f" ({', '.join(m.resolved)})" if m.resolved else "")
            for s, m in sorted(result.models.items())
        )
        st.caption(f"Models: {models or 'none'} · prompt versions: {prompts or 'none'}")
        st.caption(f"Review policy for the executed agent spec: {result.review_policy}")

        # --- failing examples, from the data directory ------------------------------------
        if result.detail:
            failures = service.evaluation_failures(result)
            if failures is None:
                st.caption(
                    f"Failing examples: `eval/results/{result.detail}` is not in this data "
                    "directory (it holds source data and is never committed)."
                )
            else:
                titles = {m.id: m.title for m in result.metrics}
                with st.expander(
                    f"Failing examples ({sum(len(v) for v in failures.values())})",
                    icon=":material/search:",
                ):
                    which = st.selectbox(
                        "Metric",
                        list(failures),
                        key=f"eval_failures:{result.profile}",
                        format_func=lambda i, t=titles, f=failures: f"{t.get(i, i)} ({len(f[i])})",
                    )
                    if which is not None:
                        st.dataframe(  # golden values come from source data: never Markdown
                            [{"why it failed": x} for x in failures[which]],
                            hide_index=True,
                            key=f"eval_failure_rows:{result.profile}",
                            alt="Failing golden-record examples and why each failed",
                        )
