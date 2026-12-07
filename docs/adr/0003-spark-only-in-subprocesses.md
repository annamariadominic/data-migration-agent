# 0003. All Spark work runs in short-lived subprocesses

Accepted · 2026-12-07

**Decision.** `run_pipeline`, `infer_schema` and `sample_execute` are subprocesses writing JSON artifacts; reader, profiler and validators are pure Python. `infer_schema` (full batch, samplingRatio 1.0, parseable rows only) produces the source contract; the profiler reuses its types. A shared session factory (UTC, local[*], UI off, caseSensitive, Delta via pip, `addPyFile` of dma_runtime). Standalone = `python run_pipeline.py`; `run.sh` (spark-submit --packages) is smoke-tested only.

**Why.** UI never holds a JVM; one type system; Python UDFs see the vendored runtime.
