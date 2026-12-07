"""The `dma` command line. Thin: every command calls a library or service function."""

from __future__ import annotations

from importlib import metadata
from pathlib import Path

import typer

from dma import __version__, runtime

app = typer.Typer(help="Data migration agent.", no_args_is_help=True)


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
    config: Path = typer.Option(Path("dma.yaml"), help="Path to dma.yaml."),
    env_file: str = typer.Option(".env", help="Secrets file; empty for environment only."),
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
    out: Path | None = typer.Option(None, help="Where to build the package (default: temp dir)."),
    table_format: str = typer.Option("delta", help="delta or parquet."),
    launcher: list[str] = typer.Option(
        ["python", "spark-submit"], help="python (run_pipeline.py) and/or spark-submit (run.sh)."
    ),
) -> None:
    """Build the smoke package and run it through each launcher."""
    import tempfile

    from dma.smoke import build_smoke_package, run_smoke_package

    target = out or Path(tempfile.mkdtemp(prefix="dma_smoke_")) / "smoke"
    package = build_smoke_package(target, table_format=table_format)
    typer.echo(f"smoke package: {package}")
    failed = False
    for name in launcher:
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
