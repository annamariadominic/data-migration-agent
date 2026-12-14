"""Source & Profile: a batch's contract paths and their profile on the design sample."""

import json

import streamlit as st

from dma.service import ServiceError
from dma.ui import profile_view
from dma.ui.common import batch_readiness, get_service, show_readiness

service = get_service()

st.title("Source & Profile")

migrations = service.list_migrations()
if not migrations:
    st.caption("No migrations yet. Create one on the Migrations page.")
    st.stop()

by_id = {m.migration_id: m for m in migrations}
migration_id = st.selectbox(
    "Migration", list(by_id), key="migration", format_func=lambda i: f"{by_id[i].name} · {i}"
)
batches = {b.batch_id: b for b in service.list_batches(migration_id)}
if not batches:
    st.caption("This migration has no batches yet.")
    st.stop()
batch_id = st.selectbox(
    "Batch",
    list(batches),
    key="batch",
    format_func=lambda i: f"{i} · {', '.join(f.path for f in batches[i].files)}",
)

try:
    with st.spinner("Profiling the design sample..."):
        profile = service.get_profile(migration_id, batch_id)
except ServiceError as error:
    st.error(str(error))
    st.stop()

readiness = batch_readiness(migration_id, batch_id)
if readiness is not None:
    show_readiness(readiness)
st.caption(
    f"Design sample {profile.record_count:,} records"
    f" · schema fingerprint `{profile.schema_fingerprint}` · profile `{profile.profile_id}`"
    f" (profiler v{profile.profiler_version}, sample size {profile.sample_size:,},"
    f" seed {profile.seed}, top {profile.top_k})"
)


def _values(items) -> str:
    return ", ".join(f"{json.dumps(v.value, ensure_ascii=False)} ({v.count})" for v in items)


st.subheader("Paths")
st.dataframe(
    [
        {
            "path": p.path,
            "type": p.type,
            "null rate": p.null_rate,
            "all null": p.all_null,
            "distinct": p.distinct_count,
            "top values": _values(p.top_values),
            "patterns": ", ".join(f"{x.pattern} ({x.count})" for x in p.patterns),
            "embedded": p.embedded.format if p.embedded else None,
            "elements": ", ".join(p.element_paths),
        }
        for p in profile.paths
    ],
    key="paths",
    hide_index=True,
    width="stretch",
    column_config={
        "null rate": st.column_config.ProgressColumn(
            "null rate", format="percent", min_value=0.0, max_value=1.0
        ),
    },
    alt="Every source path with its type, null rate and examples",
)

# Paths and keys come from source data: shown in tables, never as Markdown.
left, right = st.columns(2)
with left:
    st.subheader("Embedded strings")
    embedded = [p for p in profile.paths if p.embedded is not None]
    if embedded:
        st.dataframe(
            [
                {
                    "path": p.path,
                    "format": p.embedded.format,
                    "share": p.embedded.share,
                    "keys": ", ".join(p.embedded.keys),
                }
                for p in embedded
                if p.embedded is not None
            ],
            key="embedded",
            hide_index=True,
            width="stretch",
            column_config={"share": st.column_config.NumberColumn("share", format="percent")},
            alt="Fields that embed structured text, with its format, share and keys",
        )
    else:
        st.caption("No string path holds serialized objects or arrays.")
with right:
    st.subheader("Candidate keys")
    if profile.candidate_keys:
        st.dataframe(
            [
                {
                    "path": key.path,
                    "rows": "one per record" if key.row_level == "root" else key.row_level,
                }
                for key in profile.candidate_keys
            ],
            key="candidate_keys",
            hide_index=True,
            width="stretch",
            alt="Fields or field sets whose values are unique enough to be a key",
        )
    else:
        st.caption("No path is present and unique on every row of the sample.")
    st.caption("Unique on the design sample only; the design checks confirm keys on more data.")

# --- scalar encoding (ADR-0025) ---------------------------------------------------------------
st.subheader("Scalar encoding")
st.caption(
    "How each string path spells its values: as boolean, null or quoted literals, numbers, or "
    "plain text. L2 reads these to choose a column's type and whether it must be parsed; "
    "leading zeros, a fixed width or integers past 2^53 say a number is an identifier or code."
)
as_counts = (
    st.segmented_control("Show", ["Shares", "Observations"], default="Shares", key="encoding_view")
    == "Observations"
)
rows = profile_view.encoding_rows(profile.paths, counts=as_counts)
if not rows:
    st.caption(
        "No string path spells values as literals or numbers"
        + (
            "."
            if any(p.scalar_encoding for p in profile.paths)
            else " (or the profile predates it)."
        )
    )
else:
    number = (
        st.column_config.NumberColumn(format="%d")
        if as_counts
        else st.column_config.ProgressColumn(format="percent", min_value=0.0, max_value=1.0)
    )
    labels = [label for _, label in profile_view.CLASSES] + ["encoded"]
    st.dataframe(
        rows,
        key="scalar_encoding",
        hide_index=True,
        column_config={label: number for label in labels},
        alt="How strings in each path spell their values, as shares or counts",
    )

# --- from profile to design -------------------------------------------------------------------
designs = service.list_designs(migration_id)
if designs:
    latest = designs[-1]
    links = profile_view.design_links(latest.design)
    st.subheader("How the profile shaped the silver design")
    st.caption(
        f"Design v{latest.design_version:03d}: the columns L2 drew from each profiled path "
        "(its source hints), beside what the profile saw there."
    )
    st.dataframe(
        [
            {
                "path": p.path,
                "profiled type": p.type,
                "spelled as": profile_view.dominant(p.scalar_encoding) if p.scalar_encoding else "",
                "embedded": p.embedded.format if p.embedded else "",
                "null rate": p.null_rate,
                "design columns": ", ".join(links.get(p.path, [])),
            }
            for p in profile.paths
            if p.path in links
        ],
        key="profile_design",
        hide_index=True,
        column_config={
            "null rate": st.column_config.ProgressColumn(
                "null rate", format="percent", min_value=0.0, max_value=1.0
            )
        },
        alt="Which design columns each profiled path became",
    )
    unused = [p.path for p in profile.paths if p.path not in links and not p.element_paths]
    if unused:
        with st.expander(f"{len(unused)} profiled path(s) no design column names"):
            st.text("\n".join(unused))
