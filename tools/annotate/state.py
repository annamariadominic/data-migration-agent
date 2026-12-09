"""Shared state for the pages: locations, cached sources, and the draft with autosave."""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter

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


def reload() -> None:
    """Read the draft from disk. Called at the top of every run (app.py), so every page works
    on what is saved, never on a stale copy held by this browser tab."""
    try:
        st.session_state.draft = core.load_draft(loc())
    except core.DraftUnreadable as e:
        st.error(
            f"The draft file cannot be read, so nothing will be written to it: {e}. Restore a "
            f"copy from `{loc().backups}` (e.g. `annotation_draft.previous.json`), then reload.",
            icon=":material/error:",
        )
        st.stop()
    revision = st.session_state.draft["meta"].get("revision", 0)
    seen = st.session_state.get(_SEEN)
    if seen is not None and seen != revision:
        _drop_form_state()
    st.session_state[_SEEN] = revision


_SEEN = "_seen_revision"
_KEEP = {"draft", _SEEN, "_flash", "conflict"}


def _drop_form_state() -> None:
    """Another tab saved since this one last ran. Values typed here were based on the older
    draft; saving them would overwrite the newer work without any conflict being seen. Drop
    them, so every form redraws from what is saved now."""
    for key in list(st.session_state.keys()):
        if key not in _KEEP and not str(key).startswith("_next_"):
            del st.session_state[key]
    st.session_state.setdefault("_flash", []).append(
        (
            "warning",
            "Another tab saved the draft: this page now shows the saved version, and anything "
            "typed here but not saved was discarded.",
        )
    )


def draft() -> dict:
    if "draft" not in st.session_state:
        reload()
    return st.session_state.draft


def save(message: str | None = None) -> bool:
    """Write the draft now. Partial or invalid work is saved too; validation never blocks it.
    Returns False, saving nothing, if another tab saved in between."""
    try:
        core.save_draft(loc(), draft())
    except core.DraftConflict as e:
        st.session_state.conflict = str(e)
        reload()
        return False
    st.session_state[_SEEN] = draft()["meta"]["revision"]  # this tab's own save
    if message:
        st.toast(message, icon=":material/save:")
    return True


def select_next(key: str, value: str) -> None:
    """Make a selectbox show `value` on the next run (set before it is drawn)."""
    st.session_state[f"_next_{key}"] = value


def selection(key: str, options: list[str]) -> None:
    """Apply a pending selection, and drop a selection that is no longer an option (e.g. a
    deleted item). Call before drawing the selectbox, which then takes no `index`."""
    pending = st.session_state.pop(f"_next_{key}", None)
    if pending in options:
        st.session_state[key] = pending
    elif st.session_state.get(key) not in options:
        st.session_state[key] = options[min(1, len(options) - 1)]


def table_key(name: str) -> str:
    """A dataframe key that changes after each save or delete, clearing its row selection."""
    return f"{name}_{st.session_state.get(f'_rev_{name}', 0)}"


def reset_table(name: str) -> None:
    st.session_state[f"_rev_{name}"] = st.session_state.get(f"_rev_{name}", 0) + 1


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


def done(message: str, kind: str = "success") -> None:
    """Rerun now, showing `message` on the next run (where the sidebar is up to date)."""
    st.session_state.setdefault("_flash", []).append((kind, message))
    st.rerun()


def show_flash() -> None:
    for kind, message in st.session_state.pop("_flash", []):
        if kind == "success":
            st.toast(message, icon=":material/save:")
        else:
            getattr(st, kind)(message)


NAME = re.compile(r"[a-z_][a-z0-9_]*")


def name_problem(name: str, taken: list[str]) -> str | None:
    """Why `name` cannot be used for a new or renamed entity or gold table, if it cannot."""
    if not NAME.fullmatch(name):
        return f"{name!r} is not a snake_case name ([a-z_][a-z0-9_]*)"
    if name in taken:
        return f"{name!r} is already used"
    return None


def labels(items: list[dict]) -> dict[str, str]:
    """Selectbox labels by uid; repeated names get a position suffix so they stay apart."""
    counts = Counter(i["name"] for i in items)
    return {
        i["_uid"]: (i["name"] or "(unnamed)") + (f"  · #{n + 1}" if counts[i["name"]] > 1 else "")
        for n, i in enumerate(items)
    }
