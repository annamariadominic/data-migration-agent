# 0013. Synchronous service; file-backed job runner from M2

Accepted · 2026-12-07

**Decision.** Service functions are synchronous and return models. M1 uses blocking calls with a spinner; M2 adds a detached job runner with atomic status files, per-job logs, PID-checked lock (one job per migration) and `st.fragment` polling. UI imports only `dma.service` and `dma.spec`.

**Why.** Live LLM passes outlast a Streamlit rerun; no database needed for single-writer safety.
