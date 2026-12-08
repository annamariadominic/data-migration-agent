"""Entry point: `uv run dma ui`, or `uv run streamlit run src/dma/ui/app.py`."""

import streamlit as st

from dma.ui.navigation import PAGES

st.set_page_config(page_title="dma", page_icon=":material/swap_horiz:", layout="wide")
page = st.navigation([st.Page(path, title=title, icon=icon) for path, title, icon in PAGES])
page.run()
