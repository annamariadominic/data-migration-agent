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
