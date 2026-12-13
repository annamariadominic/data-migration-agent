"""Helpers shared by the app's pages."""

from __future__ import annotations

import os

import streamlit as st

from dma.service import Service, ServiceError, open_service
from dma.ui.source_readiness import (
    BLOCKED_TITLE,
    GUARDRAIL_NOTE,
    PASSED_TITLE,
    Readiness,
    assess,
)

CONFIG_ENV = "DMA_CONFIG"


def config_path() -> str:
    """The dma.yaml the app uses: $DMA_CONFIG, else dma.yaml in the working folder."""
    return os.environ.get(CONFIG_ENV, "dma.yaml")


@st.cache_resource(show_spinner=False)
def _service_for(path: str) -> Service:
    return open_service(path)


def get_service() -> Service:
    return _service_for(config_path())


def not_built(title: str, what: str) -> None:
    """Body of a page that a later ticket builds."""
    st.title(title)
    st.info(f"This page is not built yet. {what}")


def pick_migration(service: Service, key: str) -> str | None:
    """A migration select box, newest first; None (with a hint) when there are none."""
    names = service.list_migration_names()
    if not names:
        st.caption("No migrations yet. Create one on the Migrations page.")
        return None
    return st.selectbox(
        "Migration", list(names), key=key, format_func=lambda i: f"{names[i]} · {i}"
    )


def spec_label(origin: str) -> str:
    return "Hand-written spec (development)" if origin == "hand_written" else origin


# --- Migration readiness (provisional UI guardrail, see dma.ui.source_readiness) ------------


@st.cache_data(show_spinner=False, max_entries=256)
def _readiness_for(path: str, migration_id: str, batch_id: str) -> Readiness:
    """A batch's readiness; its contract never changes once registered, so it is cached."""
    service = _service_for(path)
    batch = service.get_batch(migration_id, batch_id)
    contract = service.get_contract(migration_id, batch_id)
    return assess(batch.record_count, batch.parse_error_count, contract.fields)


def batch_readiness(migration_id: str, batch_id: str) -> Readiness | None:
    """The batch's readiness, or None when its contract cannot be read (the page that needs
    the contract reports that itself)."""
    try:
        return _readiness_for(config_path(), migration_id, batch_id)
    except ServiceError:
        return None


def show_readiness(readiness: Readiness) -> None:
    """The compact readiness panel: counts, the AI design verdict and what the check is."""
    with st.container(border=True, key="readiness"):
        st.subheader("Migration readiness")
        cols = st.columns(5)
        cols[0].metric("Records", f"{readiness.record_count:,}")
        cols[1].metric("Parse errors", f"{readiness.parse_error_count:,}")
        cols[2].metric("Source paths", f"{readiness.path_count:,}")
        cols[3].metric("Source leaves", f"{readiness.leaf_count:,}")
        cols[4].metric("AI design", "Ready" if readiness.ai_design_ready else "Unavailable")
        if readiness.ai_design_ready:
            st.success(
                readiness.passed_message(), title=PASSED_TITLE, icon=":material/check_circle:"
            )
        else:
            show_design_blocked(readiness, note=False)
        st.caption(GUARDRAIL_NOTE)


def show_design_blocked(readiness: Readiness, *, note: bool = True) -> None:
    """The warning shown where L1 or L2 would start on a batch past the limit."""
    st.warning(readiness.blocked_message(), title=BLOCKED_TITLE, icon=":material/block:")
    if note:
        st.caption(GUARDRAIL_NOTE)
