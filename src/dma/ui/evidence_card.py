"""Structured evidence for one mapping: the chain, the signals, input and output examples,
target quality and why it is in review, instead of one long text dump.

Paths, rationales, verifier explanations, findings and sample values come from source data
or LLM output: they are shown with st.text, st.code or st.dataframe, never as Markdown.
Targets (`entity.column`) and operator names are validated identifiers and may be Markdown.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Literal

import streamlit as st

from dma.service import review
from dma.service.review_guide import CATEGORY_TITLES, Category, Placement
from dma.spec.models import Mapping
from dma.spec.operators import OperatorCall

BadgeColor = Literal["red", "orange", "yellow", "blue", "green", "violet", "gray"]
PILE_COLORS: dict[Category, BadgeColor] = {
    "bulk": "green",
    "individual": "blue",
    "quality": "orange",
    "blocked": "red",
    "decided": "gray",
}


def step_text(call: OperatorCall) -> str:
    """One step as `op(arg=value, ...)`, its arguments as JSON."""
    args = call.model_dump(mode="json", exclude={"op"}, exclude_none=True)
    inner = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
    return f"{call.op}({inner})"


def chain_text(m: Mapping) -> str:
    if m.unsupported is not None:
        return "unsupported: the column stays null"
    return " | ".join(c.op for c in m.transform) or "identity"


def value_text(value: object) -> str:
    if value is None:
        return "null"
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def show_card(m: Mapping, placement: Placement, *, deferred_detail: Sequence[str] = ()) -> None:
    """The mapping's evidence card (no actions: the page adds the decision controls)."""
    evidence = m.evidence
    with st.container(horizontal=True, vertical_alignment="center"):
        st.markdown(f"#### {m.mapping_id} · {m.target}")
        st.badge(
            CATEGORY_TITLES[placement.category],
            color=PILE_COLORS[placement.category],
        )
        st.badge(review.status_text(m).replace("_", " "), color="gray")
    if placement.category == "quality":
        st.markdown(":orange[**Explicit acknowledgement required**]")
    if placement.reasons:
        st.caption("Why it is here")
        st.text("\n".join(f"• {r}" for r in placement.reasons))
    for line in deferred_detail:
        st.text(f"• {line}")

    sources = ", ".join(str(p) for p in m.source_paths) or "-"
    sample = evidence.sample if evidence else None
    verification = evidence.verification if evidence else None
    with st.container(horizontal=True):
        st.metric(
            "Evidence score",
            "-" if evidence is None else evidence.score,
            help="A heuristic of five signals, 0 to 100; not a probability.",
            border=True,
        )
        st.metric(
            "Failed transformations",
            "-" if sample is None else f"{sample.failed:,}",
            border=True,
        )
        st.metric(
            "Verifier (L5)",
            "not asked" if verification is None else verification.verdict.capitalize(),
            border=True,
        )
        st.metric("Target quality", review.target_quality_text(m).split(" (")[0], border=True)

    st.caption("Source")
    st.text(sources)
    st.caption("Transformation")
    if m.unsupported is not None:
        st.text(f"Unsupported: {m.unsupported}")
    else:
        st.code(
            "\n".join(step_text(c) for c in m.transform) or "identity (no step)",
            language=None,
        )
    if m.rationale:
        st.caption("Proposer's rationale (L4)")
        st.text(m.rationale)

    if evidence is not None and evidence.pairs:
        st.caption("Input and output examples from the validation sample")
        st.dataframe(
            [
                {
                    "source": " | ".join(value_text(v) for v in p.input),
                    "output": value_text(p.output),
                    "rows": p.count,
                    "why shown": p.kind,
                }
                for p in evidence.pairs
            ],
            hide_index=True,
            key=f"pairs_{m.mapping_id}",
            alt="Sample source values and what this mapping turns them into",
        )
    if sample is not None:
        st.caption(
            f"Sample: {sample.rows:,} rows, {sample.non_null_inputs:,} with input, "
            f"{sample.non_null_outputs:,} outputs, {sample.nulls_introduced:,} nulls "
            f"introduced, {sample.failed:,} failed."
        )
    quality = evidence.representation if evidence else None
    if quality is not None:
        st.caption("Target quality")
        st.text(quality.detail + "".join(f"\n• {f}" for f in quality.findings))
    if verification is not None and verification.explanation:
        st.caption("Verifier explanation")
        st.text(verification.explanation)
    if m.refinement:
        st.caption("Suggested refinement")
        st.text(m.refinement)

    if evidence is not None:
        with st.expander("Signals and candidates"):
            st.dataframe(
                [
                    {
                        "signal": name,
                        "state": s.state.replace("_", " "),
                        "level": s.level or "",
                        "points": s.points,
                        "detail": s.detail,
                    }
                    for name, s in evidence.signals.items()
                ],
                hide_index=True,
                key=f"signals_{m.mapping_id}",
                alt="Signals behind this mapping's evidence score",
            )
            if evidence.candidates:
                st.dataframe(
                    [
                        {
                            "candidate": ", ".join(str(p) for p in c.source_paths),
                            "origin": c.origin,
                            "plausible": c.plausible,
                            "why": c.why,
                        }
                        for c in evidence.candidates
                    ],
                    hide_index=True,
                    key=f"candidates_{m.mapping_id}",
                    alt="Other source fields considered for this target, with their origin",
                )
    with st.expander("All evidence as text"):
        st.text("\n".join(review.evidence_lines(m)))
