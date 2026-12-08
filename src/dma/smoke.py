"""Environment smoke package: a tiny standalone Spark job built the way generated packages are.

It vendors the runtime as `dma_runtime`, so it proves the session factory, Delta, the Parquet
fallback, `addPyFile` shipping for Python UDFs and both launch paths (`python run_pipeline.py`
and `run.sh`) work on this machine before any real pipeline exists.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from dma import runtime

SPARK_VERSION = "4.0.1"
DELTA_VERSION = "4.0.1"

_RUN_PIPELINE = '''"""Smoke job: write a table, read it back, run a UDF that imports the runtime."""

import argparse
import json
from pathlib import Path

import yaml
from pyspark.sql import functions as F
from pyspark.sql.types import StringType

from dma_runtime.io import read_table, write_table
from dma_runtime.session import build_session


def _upper(value):
    import dma_runtime  # noqa: F401  proves workers can import the shipped runtime

    return None if value is None else value.upper()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    config_path = Path(parser.parse_args().config).resolve()
    config = yaml.safe_load(config_path.read_text())
    table_format = config["table_format"]
    output = (config_path.parent / config["output"]).resolve()

    spark = build_session(app_name="dma-smoke", table_format=table_format)
    df = spark.createDataFrame([("a",), ("b",), ("c",)], "letter string")
    write_table(df, output / "smoke_table", table_format)
    back = read_table(spark, output / "smoke_table", table_format)
    upper = F.udf(_upper, StringType())
    values = sorted(r.v for r in back.select(upper("letter").alias("v")).collect())
    result = {"table_format": table_format, "rows_read_back": back.count(), "udf_values": values}
    (output / "smoke_result.json").write_text(json.dumps(result))
    spark.stop()


if __name__ == "__main__":
    main()
'''

_RUN_SH = f"""#!/bin/sh
# Launch with spark-submit (Spark {SPARK_VERSION}): $SPARK_HOME if set, else PATH.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
SPARK_SUBMIT="${{SPARK_HOME:+$SPARK_HOME/bin/}}spark-submit"
exec "$SPARK_SUBMIT" \\
  --packages io.delta:delta-spark_2.13:{DELTA_VERSION} \\
  --conf spark.sql.extensions=io.delta.sql.DeltaSparkSessionExtension \\
  --conf spark.sql.catalog.spark_catalog=org.apache.spark.sql.delta.catalog.DeltaCatalog \\
  "$HERE/run_pipeline.py" "$@"
"""


_MARKER = ".dma-smoke-package"


def build_smoke_package(target: Path | str, table_format: str = "delta") -> Path:
    """Write the smoke package into `target` and return its path.

    `target` may be missing, an empty folder or an earlier smoke package (which is replaced);
    anything else raises FileExistsError, so no unrelated folder is ever deleted.
    """
    target = Path(target)
    if target.is_dir() and not (target / _MARKER).is_file() and any(target.iterdir()):
        raise FileExistsError(f"{target} is not empty and not a smoke package; pick another")
    if target.exists() and not target.is_dir():
        raise FileExistsError(f"{target} is a file; pick a folder for the smoke package")
    if target.exists():
        shutil.rmtree(target)
    vendored = target / "dma_runtime"
    vendored.mkdir(parents=True)
    (target / _MARKER).write_text("built by `dma smoke`; safe to replace\n")
    source = Path(runtime.__file__).parent
    for path in sorted(source.glob("*.py")):
        shutil.copy2(path, vendored / path.name)
    (vendored / "VERSION").write_text(
        f"runtime {runtime.VERSION}\nruff {metadata.version('ruff')}\n"
    )
    (target / "run_pipeline.py").write_text(_RUN_PIPELINE)
    run_sh = target / "run.sh"
    run_sh.write_text(_RUN_SH)
    run_sh.chmod(run_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    (target / "config.yaml").write_text(f"table_format: {table_format}\noutput: output\n")
    (target / "requirements.txt").write_text(
        f"pyspark=={SPARK_VERSION}\ndelta-spark=={DELTA_VERSION}\n"
        f"pyyaml=={metadata.version('pyyaml')}\n"
    )
    return target


@dataclass(frozen=True)
class SmokeOutcome:
    launcher: str
    returncode: int
    result: dict | None
    stderr_tail: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.result is not None


def run_smoke_package(
    package: Path | str, launcher: str = "python", cwd: Path | str | None = None
) -> SmokeOutcome:
    """Run the package via `python run_pipeline.py` or `run.sh`, from `cwd` (default: package)."""
    package = Path(package).resolve()
    if launcher == "python":
        cmd = [sys.executable, str(package / "run_pipeline.py")]
    elif launcher == "spark-submit":
        cmd = [str(package / "run.sh")]
    else:
        raise ValueError(f"launcher must be 'python' or 'spark-submit', not {launcher!r}")
    cmd += ["--config", str(package / "config.yaml")]
    env = {**os.environ, "PYTHONPATH": ""}  # the package must not lean on the app's import path
    result_file = package / "output" / "smoke_result.json"
    result_file.unlink(missing_ok=True)
    proc = subprocess.run(
        cmd, cwd=cwd or package, env=env, capture_output=True, text=True, timeout=900
    )
    result = json.loads(result_file.read_text()) if result_file.exists() else None
    return SmokeOutcome(launcher, proc.returncode, result, proc.stderr[-3000:])
