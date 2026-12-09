"""Shared state for the pages: locations, cached sources, and the draft with autosave."""

from __future__ import annotations

import argparse
import sys

import core
import streamlit as st


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir")
    parser.add_argument("--workspace")
    return parser.parse_known_args(sys.argv[1:])[0]


@st.cache_resource
def loc() -> core.Locations:
    args = _args()
    return core.locations(args.data_dir, args.workspace)


@st.cache_resource
def yelp_source() -> core.Source | None:
    samples = loc().samples()
    return core.load_source(samples[0]) if samples else None


@st.cache_resource
def fixture_source() -> core.Source:
    return core.load_source(core.FIXTURE_FILE)


@st.cache_resource
def artifacts() -> tuple[dict | None, dict | None, str]:
    src = yelp_source()
    if src is None:
        return None, None, "no sample in the data directory"
    return core.find_batch_artifacts(loc().workspace, src.sha256)


def source(which: str) -> core.Source | None:
    return yelp_source() if which == "yelp" else fixture_source()


def draft() -> dict:
    if "draft" not in st.session_state:
        st.session_state.draft = core.load_draft(loc())
    return st.session_state.draft


def save(message: str | None = None) -> None:
    core.save_draft(loc(), draft())
    if message:
        st.toast(message, icon=":material/save:")


def entities() -> list[dict]:
    return draft()["design"]["entities"]


def entity(name: str) -> dict | None:
    return next((e for e in entities() if e["name"] == name), None)


def column_refs() -> list[str]:
    return [f"{e['name']}.{c['name']}" for e in entities() for c in e["columns"]]


def column_type(ref: str) -> str:
    ent, col = ref.split(".")
    e = entity(ent)
    return next((c["type"] for c in e["columns"] if c["name"] == col), "string") if e else "string"


def table_names() -> list[str]:
    d = draft()["design"]
    return [e["name"] for e in d["entities"]] + [g["name"] for g in d["gold"]]


def paths() -> list[str]:
    return core.contract_paths(artifacts()[0])


def profile_by_path() -> dict[str, dict]:
    profile = artifacts()[1]
    return {p["path"]: p for p in profile["paths"]} if profile else {}


def path_stats(path: str) -> None:
    """Deterministic profile statistics for one path, inline."""
    prof = profile_by_path().get(path)
    if prof is None:
        st.caption(f"`{path}`: no profile statistics (an @elem path or a path not in the contract)")
        return
    top = ", ".join(f"{v['value']!r} ×{v['count']}" for v in prof["top_values"][:5]) or "—"
    emb = prof.get("embedded")
    extra = f" · embedded {emb['format']} keys: {', '.join(emb['keys'][:12])}" if emb else ""
    st.caption(
        f"`{path}` · {prof['type']} · nulls {prof['null_rate']:.1%} · "
        f"distinct {prof['distinct_count']} · top: {top}{extra}"
    )


def clear(prefix: str) -> None:
    """Forget widget values under a key prefix, so the next form starts empty."""
    for k in [k for k in st.session_state if isinstance(k, str) and k.startswith(prefix)]:
        del st.session_state[k]
