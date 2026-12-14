"""Runs & Report: run a spec on a batch, then each run's tables, counts and previews."""

import streamlit as st

from dma.service import ServiceError, SpecNotReady, report_charts
from dma.service.models import TableReport
from dma.ui.common import get_service, pick_migration, spec_label

_OUTCOMES = ("all_loaded", "mixed", "all_quarantined", "all_deduplicated", "none_expected")
_OUTCOME_TEXT = {
    "warn": "warned",
    "quarantine": "rows quarantined",
    "fail": "table failed",
}


def _visible(row: dict) -> dict:
    """A row's own columns, then its ordinal and position, without long internal ids."""
    shown = {k: v for k, v in row.items() if not k.startswith("_")}
    return shown | {k: row[k] for k in ("_src_ordinal", "_src_pos") if k in row}


service = get_service()

st.title("Runs & Report")

migration_id = pick_migration(service, key="run_migration")
if migration_id is None:
    st.stop()
assert migration_id is not None

with st.container(border=True):
    st.subheader("Run")
    batches = service.list_batches(migration_id)
    if not batches:
        st.caption("This migration has no batch yet.")
        st.stop()
    batch_id = st.selectbox(
        "Batch",
        [b.batch_id for b in batches],
        key="run_batch",
        format_func=lambda i: next(
            f"{i} · {b.record_count:,} records" for b in batches if b.batch_id == i
        ),
    )
    if st.button("Use hand-written spec (development)", key="use_dev_spec"):
        try:
            saved = service.use_dev_spec(migration_id, batch_id)
            st.success(f"Saved spec v{saved.spec_version}, pinned to batch `{batch_id}`.")
        except ServiceError as error:
            st.error(str(error))
    specs = service.list_specs(migration_id)
    if specs:
        st.markdown(f"**Spec v{specs[-1].spec_version}:** {spec_label(specs[-1].origin)}")
    else:
        st.caption("No spec yet. Use the hand-written development spec to try a run.")

    findings = service.check_readiness(migration_id, batch_id) if specs else []
    if findings:
        st.warning("The spec cannot run on this batch:\n\n" + "\n".join(f"- {f}" for f in findings))
    if st.button("Run pipeline", key="run", type="primary", disabled=not specs or bool(findings)):
        try:
            with st.spinner("Running the pipeline. Spark takes a minute to start..."):
                run = service.run_pipeline(migration_id, batch_id)
            st.session_state["report_run"] = run.run_id  # show the run just finished
            if run.status == "published":
                st.success(f"Run `{run.run_id}` published every table.")
            else:
                st.error(f"Run `{run.run_id}` finished {run.status}. See its report below.")
        except SpecNotReady as error:
            st.error(str(error))

runs = service.list_runs(migration_id)
if not runs:
    st.caption("No runs yet.")
    st.stop()

st.subheader("Report")
run_id = st.selectbox("Run", [r.run_id for r in runs], key="report_run")
run = service.get_run(migration_id, run_id)
duration = f"{run.duration_seconds:.0f} s" if run.duration_seconds is not None else "-"
st.markdown(
    f"**{run.status or 'unknown'}** · exit code {run.exit_code} · {duration}"
    f" · spec v{run.spec_version} · batch `{run.batch_id}` · code `{run.code_hash}`"
)
if run.error:
    st.error("The run failed outside its report:")
    st.code(run.error, language="text")
# only the spec the run recorded: a run without one is never attributed the latest spec
run_spec = None
if run.spec_version is not None:
    try:
        run_spec = service.get_spec(migration_id, run.spec_version)
    except ServiceError:
        run_spec = None
run_design = run_spec.design if run_spec is not None else None
validation = run_design.validation if run_design is not None else None
if run_design is not None and validation is not None and validation.status == "overridden":
    # the reason is the user's text: st.text, never Markdown
    st.warning(
        f"Design v{run_design.design_version:03d} failed its data checks; "
        f"{validation.who or 'someone'} chose to proceed with this reason:"
    )
    st.text(validation.reason)
    st.dataframe(
        [{"failed check": f} for f in validation.findings],
        hide_index=True,
        alt="Design checks that failed before the reviewer chose to proceed",
    )
report = service.get_report(migration_id, run_id)
if report is None:
    st.caption("This run has no readable report.")
    st.stop()
assert report is not None


def _count(value: int | None) -> str:
    return "" if value is None else f"{value:,}"


def _with_parent(t: TableReport) -> str:
    """Rows quarantined or deduplicated because their owner's row in the record was
    (ADR-0022); part of the quarantined and deduplicated counts, not added to them."""
    if t.parent_quarantined is None and t.parent_deduplicated is None:
        return ""
    return f"{t.parent_quarantined or 0:,} quarantined, {t.parent_deduplicated or 0:,} deduplicated"


summary = report_charts.summarize(dict(report.tables))
_ALERT = {
    "published": (st.success, "Migration published", ":material/check_circle:"),
    "partially_published": (st.warning, "Migration partially published", ":material/warning:"),
}
show, headline, icon = _ALERT.get(
    report.status or "", (st.error, f"Run {report.status or 'did not finish'}", ":material/error:")
)
show(
    f"{summary.published} of {summary.tables} tables published from spec "
    f"v{report.spec_version} on batch {report.batch_id}.",
    title=headline,
    icon=icon,
)
retention = summary.retention
tiles = [
    (
        "Retention",
        "-" if retention is None else f"{retention:.1%}",
        "Silver input rows not quarantined: loaded, or a duplicate of a row that was kept.",
    ),
    ("Tables published", f"{summary.published} / {summary.tables}", None),
    (
        "Transformation failures",
        f"{summary.failures:,}",
        "Rows that failed to parse or to transform. Each is quarantined, not lost.",
    ),
    ("Quarantined", f"{summary.quarantined:,}", None),
    (
        "Duplicates removed",
        f"{summary.deduplicated:,}",
        "Rows whose dedup key an earlier row already held. Each is in the dedup log.",
    ),
    ("Gold tables", f"{summary.gold_published}", None),
]
for row in (tiles[:3], tiles[3:]):
    for column, (label, value, help_text) in zip(st.columns(3), row, strict=True):
        with column:
            st.metric(label, value, help=help_text, border=True, height="stretch")
if summary.source_records is not None:
    st.caption(f"{summary.source_records:,} source records read into bronze.")


@st.cache_data(max_entries=32, show_spinner=False)
def _full_table(migration_id: str, run_id: str, table: str) -> report_charts.Frame | None:
    """A published table read whole; runs never change once written, so it is cached."""
    try:
        return service.read_run_table(migration_id, run_id, table).to_pandas()
    except ServiceError:
        return None


tables_tab, disposition_tab, rules_tab, gold_tab = st.tabs(
    [
        ":material/table_chart: Tables",
        ":material/account_tree: Disposition",
        ":material/rule: Quality rules",
        ":material/insights: Gold insights",
    ]
)

with tables_tab:
    st.table(
        [
            {
                "table": name,
                "layer": t.layer,
                "status": t.status,
                "rows": "-" if t.row_count is None else f"{t.row_count:,}",
                "parse errors": _count(t.parse_errors),
                "transform failed": _count(t.transform_failed),
                "quarantined": _count(t.quarantined),
                "deduplicated": _count(t.deduplicated),
                "with parent": _with_parent(t),
                "filtered": _count(t.filtered),
            }
            for name, t in report.tables.items()
        ],
        alt="Each table's status and rows loaded, quarantined and deduplicated",
    )
    for name, table in report.tables.items():
        if table.status != "published":
            st.error(f"`{name}` {table.status}: {table.reason or 'no reason recorded'}")
    for name, table in report.tables.items():
        if table.status != "published" or table.row_count is None:
            continue  # data only from published tables
        st.markdown(f"**{name}** · first {len(table.preview)} of {table.row_count:,} rows")
        st.dataframe(list(table.preview), hide_index=True, alt="First rows of this published table")

with disposition_tab:
    st.caption(
        "The disposition ledger accounts for every source record in every silver table: its "
        "rows were all loaded, all quarantined, all removed as duplicates, a mix, or none "
        "were expected (an empty array)."
    )
    ledger = report.ledger
    if ledger is None:
        st.caption("This run wrote no ledger.")
    elif ledger.status == "failed":
        st.error(f"The disposition ledger could not be written: {ledger.reason}")
    else:
        outcomes = ", ".join(f"{k} {v:,}" for k, v in ledger.outcomes.items())
        st.caption(f"Disposition ledger: {_count(ledger.row_count)} rows ({outcomes})")
        try:
            counted = service.ledger_outcomes(migration_id, run_id)
        except ServiceError as error:
            counted = []
            st.caption(f"Per-table counts unavailable: {error}")
        if counted:
            frame = report_charts.ledger_frame(counted, _OUTCOMES)
            st.echarts_chart(
                {
                    "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
                    "legend": {"top": 0},
                    "grid": {"left": 8, "right": 24, "top": 36, "bottom": 8, "containLabel": True},
                    "xAxis": {"type": "value"},
                    "yAxis": {"type": "category"},
                    "dataset": {"source": frame},
                    "series": [
                        {
                            "type": "bar",
                            "stack": "records",
                            "name": c,
                            "encode": {"x": c, "y": "table"},
                        }
                        for c in frame.columns
                        if c != "table"
                    ],
                },
                height=max(160, 70 * len(frame) + 60),
                key="ledger_chart",
                alt="Source records per silver table by disposition outcome",
            )

with rules_tab:
    st.markdown(
        "**Severity** · `warn`: counted only · `quarantine`: the failing row is set aside "
        "with its rule id, the table still publishes · `fail`: the whole table does not "
        "publish. **Level** · `row` rules judge each row; `table` rules judge the table."
    )
    for name, table in report.tables.items():
        if table.layer == "bronze" or table.status == "blocked":
            continue
        failed = sum(1 for r in table.rules if r.failed)
        title = f"{name} · {len(table.rules)} rule(s), {failed} with failures"
        with st.expander(title, icon=":material/rule:"):
            if table.rules:
                st.table(
                    [
                        {
                            "rule": r.rule_id,
                            "kind": r.kind,
                            "column": r.column,
                            "severity": r.severity,
                            "level": r.level,
                            "failed rows": f"{r.failed:,}",
                            "outcome": _OUTCOME_TEXT[r.severity] if r.failed else "passed",
                        }
                        for r in table.rules
                    ],
                    alt="This table's quality rules, their severity and outcome",
                )
            if table.layer != "silver":
                st.caption("Gold quarantines nothing: a failing rule stops the whole table.")
                continue
            quarantine = table.quarantine
            if quarantine is not None and quarantine.reasons:
                st.markdown(f"**Quarantine reasons** · {quarantine.row_count:,} rows")
                st.table(
                    [{"reason": k, "rows": f"{v:,}"} for k, v in quarantine.reasons.items()],
                    alt="Why rows were quarantined, with how many rows each",
                )
            else:
                st.caption("Nothing was quarantined.")
            dedup_log = table.dedup_log
            if dedup_log is not None and dedup_log.reasons:
                st.markdown(f"**Discarded by dedup** · {dedup_log.row_count:,} rows")
                st.table(
                    [{"disposition": k, "rows": f"{v:,}"} for k, v in dedup_log.reasons.items()],
                    alt="How many rows dedup discarded, by disposition",
                )
                try:
                    pairs = service.dedup_examples(migration_id, run_id, name, limit=20)
                except ServiceError:
                    pairs = []
                if pairs:
                    st.caption("Each discarded row beside the row that kept its key:")
                    st.dataframe(
                        [
                            {"row": f"{n + 1} · discarded"} | _visible(p.discarded)
                            for n, p in enumerate(pairs)
                        ]
                        + [
                            {"row": f"{n + 1} · kept"} | _visible(p.kept or {})
                            for n, p in enumerate(pairs)
                        ],
                        hide_index=True,
                        key=f"dedup_pairs_{name}",
                        alt="Each discarded duplicate beside the row that kept its key",
                    )
                st.caption(f"Each row, with the occurrence kept instead: `{dedup_log.path}`")

with gold_tab:
    gold = [n for n, t in report.tables.items() if t.layer == "gold" and t.status == "published"]
    if not gold:
        st.caption("This run published no gold table.")
    else:
        chosen = st.selectbox("Gold table", gold, key="gold_table")
        entry = report.tables[chosen]
        frame = _full_table(migration_id, run_id, chosen)
        if frame is None:
            frame = report_charts.frame(entry.preview)
            st.caption(
                f"The table's files cannot be read here: charting the {len(frame)}-row preview."
            )
        cols = report_charts.columns(frame)
        if frame.empty or not cols.dimensions or not cols.measures:
            st.caption("No dimension and measure to chart.")
        else:
            with st.container(horizontal=True, vertical_alignment="bottom"):
                dimension = st.selectbox("Group by", cols.dimensions, key="gold_dimension")
                measure = st.selectbox("Measure", cols.measures, key="gold_measure")
                splits = [
                    d
                    for d in report_charts.split_candidates(frame, cols.dimensions)
                    if d != dimension
                ]
                split = st.selectbox(
                    "Split by", [None, *splits], key="gold_split", format_func=lambda d: d or "-"
                )
                aggregations: list[report_charts.Aggregation] = ["sum", "mean", "max", "min"]
                how = st.selectbox(
                    "Aggregate",
                    aggregations,
                    index=aggregations.index(report_charts.default_aggregation(measure)),
                    key=f"gold_how:{measure}",
                )
                top = st.number_input("Top", 5, 100, 15, step=5, key="gold_top")
            table = report_charts.aggregate(frame, dimension, measure, how, split, int(top))
            st.echarts_chart(
                report_charts.bar_option(table, dimension, f"{how} of {measure} by {dimension}"),
                height=max(220, 28 * len(table) + 80),
                key="gold_chart",
                alt=f"{how} of {measure} by {dimension} in {chosen}",
            )
            if how == "mean" and len(frame) > len(table):
                st.caption("A mean of the table's rows: unweighted by any count column.")
        with st.expander(f"All {len(frame):,} rows of {chosen}"):
            st.dataframe(
                frame, hide_index=True, key="gold_rows", alt="Every row of the chosen gold table"
            )
