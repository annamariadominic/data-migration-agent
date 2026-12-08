"""The `dma` command line. Thin: every command calls a library or service function."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from dma import __version__, runtime

if TYPE_CHECKING:
    from dma.service import Service

app = typer.Typer(help="Data migration agent.", no_args_is_help=True)
migration_app = typer.Typer(help="Create and list migrations.", no_args_is_help=True)
batch_app = typer.Typer(help="Register input batches.", no_args_is_help=True)
run_app = typer.Typer(help="List runs.", no_args_is_help=True)
app.add_typer(migration_app, name="migration")
app.add_typer(batch_app, name="batch")
app.add_typer(run_app, name="run")

ConfigOption = Annotated[Path, typer.Option(help="Path to dma.yaml.")]


@app.callback()
def main() -> None:
    """Data migration agent."""


@app.command()
def version() -> None:
    """Show package, runtime, Spark and Delta versions."""
    typer.echo(f"dma {__version__}")
    typer.echo(f"runtime {runtime.VERSION}")
    typer.echo(f"pyspark {metadata.version('pyspark')}")
    typer.echo(f"delta-spark {metadata.version('delta-spark')}")


@app.command()
def doctor(
    config: Annotated[Path, typer.Option(help="Path to dma.yaml.")] = Path("dma.yaml"),
    env_file: Annotated[
        str, typer.Option(help="Secrets file; empty for environment only.")
    ] = ".env",
) -> None:
    """Check Python, Java, Spark, Delta, config and API keys."""
    from dma.doctor import run_checks

    checks = run_checks(config, env_file or None)
    for check in checks:
        typer.echo(check.line())
    if any(c.status == "FAIL" for c in checks):
        raise typer.Exit(1)


@app.command()
def smoke(
    out: Annotated[
        Path | None, typer.Option(help="Where to build the package (default: temp dir).")
    ] = None,
    table_format: Annotated[str, typer.Option(help="delta or parquet.")] = "delta",
    launcher: Annotated[
        list[str] | None,
        typer.Option(help="python (run_pipeline.py) and/or spark-submit (run.sh); default both."),
    ] = None,
) -> None:
    """Build the smoke package and run it through each launcher."""
    import tempfile

    from dma.smoke import build_smoke_package, run_smoke_package

    target = out or Path(tempfile.mkdtemp(prefix="dma_smoke_")) / "smoke"
    package = build_smoke_package(target, table_format=table_format)
    typer.echo(f"smoke package: {package}")
    failed = False
    for name in launcher or ["python", "spark-submit"]:
        outcome = run_smoke_package(package, launcher=name)
        if outcome.ok and outcome.result is not None:
            rows = outcome.result["rows_read_back"]
            typer.echo(f"ok    {name} launcher ({table_format}): {rows} rows read back")
        else:
            failed = True
            typer.echo(f"FAIL  {name} launcher ({table_format}): exit {outcome.returncode}")
            typer.echo(outcome.stderr_tail)
    if failed:
        raise typer.Exit(1)


@app.command()
def ui(
    config: ConfigOption = Path("dma.yaml"),
    port: Annotated[int, typer.Option(help="Port to serve the app on.")] = 8501,
) -> None:
    """Start the Streamlit app."""
    import os
    import subprocess
    import sys

    app_path = Path(__file__).parent / "ui" / "app.py"
    env = {**os.environ, "DMA_CONFIG": str(config.resolve())}
    command = [sys.executable, "-m", "streamlit", "run", str(app_path), "--server.port", str(port)]
    raise typer.Exit(subprocess.call(command, env=env))


# --- migrations, batches, runs: thin wrappers over dma.service ---------------------------------


@contextmanager
def _service(config: Path) -> Iterator[Service]:
    """Open the service; turn its expected errors into a message and exit code 1."""
    from dma.service import ServiceError, open_service

    try:
        service = open_service(config)
    except Exception as error:  # missing file, bad YAML, invalid settings: as doctor reports it
        typer.echo(f"error: cannot load {config}: {error}", err=True)
        raise typer.Exit(1) from None
    try:
        yield service
    except ServiceError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from None


@migration_app.command("new")
def migration_new(
    name: Annotated[str, typer.Argument(help="A name for the migration.")],
    objective: Annotated[
        str | None, typer.Option(help="What the target should look like, in plain words.")
    ] = None,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Create a migration."""
    with _service(config) as service:
        migration = service.create_migration(name, objective=objective)
        typer.echo(f"created migration {migration.migration_id}")


@migration_app.command("list")
def migration_list(config: ConfigOption = Path("dma.yaml")) -> None:
    """List migrations, newest first."""
    with _service(config) as service:
        migrations = service.list_migrations()
        if not migrations:
            typer.echo("no migrations yet")
        for m in migrations:
            typer.echo(
                f"{m.migration_id}  {m.name}  "
                f"{_plural(m.batch_count, 'batch', 'batches')}  {_plural(m.run_count, 'run')}"
            )


@batch_app.command("add")
def batch_add(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    files: Annotated[list[Path], typer.Argument(help="JSON Lines files forming one batch.")],
    copy: Annotated[
        bool, typer.Option(help="Copy the files into the workspace instead of referencing them.")
    ] = False,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Register files as a batch of a migration."""
    with _service(config) as service:
        batch = service.register_files(migration_id, list(files), copy=copy)
        verb = "registered" if batch.created else "already registered:"
        typer.echo(
            f"{verb} batch {batch.batch_id}: {_plural(len(batch.files), 'file')}, "
            f"{_plural(batch.record_count, 'record')}, "
            f"{_plural(batch.parse_error_count, 'parse error')}"
        )


@batch_app.command("verify")
def batch_verify(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    batch_id: Annotated[str, typer.Argument(metavar="BATCH")],
    full_rehash: Annotated[
        bool, typer.Option(help="Re-hash every file instead of checking size and mtime.")
    ] = False,
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """Check a batch's files still match its manifest."""
    with _service(config) as service:
        batch = service.verify_batch(migration_id, batch_id, full_rehash=full_rehash)
        typer.echo(f"batch {batch.batch_id}: {_plural(len(batch.files), 'file')} unchanged")


@run_app.command("list")
def run_list(
    migration_id: Annotated[str, typer.Argument(metavar="MIGRATION")],
    config: ConfigOption = Path("dma.yaml"),
) -> None:
    """List a migration's runs, newest first."""
    with _service(config) as service:
        runs = service.list_runs(migration_id)
        if not runs:
            typer.echo("no runs yet")
        for run in runs:
            typer.echo(f"{run.run_id}  {run.status or '-'}")


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"
