"""The one way to build a Spark session (ADR-0003)."""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

from pyspark.sql import SparkSession

_DELTA_CONF = {
    "spark.sql.extensions": "io.delta.sql.DeltaSparkSessionExtension",
    "spark.sql.catalog.spark_catalog": "org.apache.spark.sql.delta.catalog.DeltaCatalog",
}


def build_session(
    app_name: str = "dma", master: str = "local[*]", table_format: str = "delta"
) -> SparkSession:
    """UTC, local, Spark UI off, WARN logs, case-sensitive, ANSI on; Delta when asked for.

    When this runtime is vendored as a top-level package (`dma_runtime`), it is zipped and
    shipped to the workers with `addPyFile`, so Python UDFs can import it from any cwd.
    """
    builder = (
        SparkSession.builder.appName(app_name)
        .master(master)
        .config("spark.sql.session.timeZone", "UTC")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.caseSensitive", "true")
        .config("spark.sql.ansi.enabled", "true")
    )
    if table_format == "delta":
        from delta import configure_spark_with_delta_pip

        for key, value in _DELTA_CONF.items():
            builder = builder.config(key, value)
        builder = configure_spark_with_delta_pip(builder)
    elif table_format != "parquet":
        raise ValueError(f"table_format must be 'delta' or 'parquet', not {table_format!r}")

    spark = builder.getOrCreate()
    spark.sparkContext.setLogLevel("WARN")
    _ship_runtime(spark)
    return spark


def _ship_runtime(spark: SparkSession) -> None:
    package = __name__.rsplit(".", 1)[0]
    if (
        "." in package
    ):  # running inside the app (`dma.runtime`): the installed package is importable
        return
    source = Path(__file__).resolve().parent
    archive = Path(tempfile.mkdtemp(prefix="dma_runtime_")) / f"{package}.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for path in sorted(source.rglob("*.py")):
            zf.write(path, Path(package) / path.relative_to(source))
    spark.sparkContext.addPyFile(str(archive))
