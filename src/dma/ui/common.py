"""Helpers shared by the app's pages."""

from __future__ import annotations

import os

import streamlit as st

from dma.service import Service, open_service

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
    migrations = service.list_migrations()
    if not migrations:
        st.caption("No migrations yet. Create one on the Migrations page.")
        return None
    names = {m.migration_id: m.name for m in migrations}
    return st.selectbox(
        "Migration", list(names), key=key, format_func=lambda i: f"{names[i]} · {i}"
    )


def spec_label(origin: str) -> str:
    return "Hand-written spec (development)" if origin == "hand_written" else origin
