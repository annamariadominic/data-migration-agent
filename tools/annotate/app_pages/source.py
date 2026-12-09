import browse
import pandas as pd
import state
import streamlit as st

from dma.spec.paths import ELEMENT, SpecPath

st.title("Inspect source")

which = st.segmented_control(
    "Source",
    ["yelp", "fixture"],
    default="yelp",
    key="src_which",
    format_func=lambda w: "Yelp sample" if w == "yelp" else "Synthetic fixture",
)
src = state.source(which or "yelp")
if src is None:
    st.error("No sample found in the data directory's samples/ folder.")
    st.stop()
st.caption(f"`{src.path}` · sha256 `{src.sha256}` · {len(src.records)} records")

view = st.segmented_control(
    "View", ["Records", "Contract & profile", "Nested paths"], default="Records", key="src_view"
)
contract, profile, where = state.artifacts()

if view == "Records":
    browse.browser(src, state.paths(), key=f"src_{which}")

elif view == "Contract & profile":
    st.caption(
        f"From `{where}`: the contract is `infer_schema`'s output over every parseable record; "
        "the profile is computed on the seeded design sample (deterministic, no LLM)."
    )
    if profile is None:
        st.warning("No profile found for this batch.")
        st.stop()
    rows = []
    for p in profile["paths"]:
        emb = p.get("embedded")
        rows.append(
            {
                "path": p["path"],
                "type": p["type"],
                "null rate": p["null_rate"],
                "distinct": p["distinct_count"],
                "top values": ", ".join(f"{v['value']!r} ×{v['count']}" for v in p["top_values"]),
                "patterns": ", ".join(f"{v['pattern']!r} ×{v['count']}" for v in p["patterns"]),
                "embedded": f"{emb['format']} ({emb['share']:.0%}): {', '.join(emb['keys'])}"
                if emb
                else "",
            }
        )
    filt = st.text_input("Filter paths", key="prof_filter")
    df = pd.DataFrame(rows)
    if filt:
        df = df[df["path"].str.contains(filt, case=False, regex=False)]
    st.dataframe(
        df,
        hide_index=True,
        height=600,
        column_config={"null rate": st.column_config.NumberColumn(format="percent")},
    )
    if profile.get("candidate_keys"):
        st.caption(
            "Candidate keys (unique and non-null on the sample): "
            + ", ".join(f"`{k['path']}` ({k['row_level']})" for k in profile["candidate_keys"])
        )

else:
    st.caption(
        "Every contract path as a tree. Struct paths group their fields; strings that "
        "hold JSON or Python-literal structures are marked in the profile view."
    )
    if contract is None:
        st.warning("No contract found.")
        st.stop()
    lines = []
    for f in contract["fields"]:
        segments = SpecPath.parse(f["path"]).segments  # a quoted key may hold a dot
        keys = [s for s in segments if isinstance(s, str)]
        depth = len(segments) - 1
        label = (keys[-1] if keys else "") + ("[]" if segments[-1] is ELEMENT else "")
        flag = " (all null)" if f["all_null"] else ""
        lines.append(f"{'    ' * depth}{label}  : {f['type']}{flag}")
    st.code("\n".join(lines), language=None)
