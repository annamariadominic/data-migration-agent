"""Source & Profile: a batch's contract paths and their profile on the design sample."""

import json

import streamlit as st

from dma.service import ServiceError
from dma.ui.common import get_service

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

batch = batches[batch_id]
cols = st.columns(4)
cols[0].metric("Records", f"{batch.record_count:,}")
cols[1].metric("Parse errors", f"{batch.parse_error_count:,}")
cols[2].metric("Design sample", f"{profile.record_count:,}")
cols[3].metric("Paths", f"{len(profile.paths):,}")
st.caption(
    f"Schema fingerprint `{profile.schema_fingerprint}` · profile `{profile.profile_id}`"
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
        )
    else:
        st.caption("No path is present and unique on every row of the sample.")
    st.caption("Unique on the design sample only; the design checks confirm keys on more data.")
