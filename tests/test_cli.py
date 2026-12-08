import pytest
from typer.testing import CliRunner

from dma.cli import app

runner = CliRunner()


@pytest.mark.unit
def test_version_reports_package_runtime_spark_and_delta():
    result = runner.invoke(app, ["version"])

    assert result.exit_code == 0
    assert "dma 0.1.0" in result.output
    assert "runtime 0.1.0" in result.output
    assert "pyspark 4.0.1" in result.output
    assert "delta-spark 4.0.1" in result.output


REPO_YAML = "dma.yaml"


def _java17_home() -> str | None:
    import os
    import subprocess

    home = os.environ.get("JAVA_HOME")
    if home:
        return home
    for cmd in (["/usr/libexec/java_home", "-v", "17"], ["brew", "--prefix", "openjdk@17"]):
        try:
            probe = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError:
            continue
        if probe.returncode == 0 and probe.stdout.strip():
            return probe.stdout.strip()
    return None


@pytest.mark.unit
def test_doctor_fails_when_java_is_missing(tmp_path):
    env = {"JAVA_HOME": str(tmp_path / "no-jdk"), "PATH": "/usr/bin:/bin"}

    result = runner.invoke(app, ["doctor", "--config", REPO_YAML, "--env-file", ""], env=env)

    assert result.exit_code == 1
    assert "FAIL  java" in result.output
    assert "JAVA_HOME" in result.output


@pytest.mark.unit
def test_doctor_passes_with_java_17_and_never_prints_keys():
    home = _java17_home()
    if home is None:
        pytest.skip("no Java 17 found; set JAVA_HOME")
    env = {"JAVA_HOME": home, "ANTHROPIC_API_KEY": "sk-ant-do-not-print", "OPENAI_API_KEY": ""}

    result = runner.invoke(app, ["doctor", "--config", REPO_YAML, "--env-file", ""], env=env)

    assert result.exit_code == 0, result.output
    assert "ok    java 17" in result.output
    assert "ok    config" in result.output
    assert "ok    ANTHROPIC_API_KEY set" in result.output
    assert "warn  OPENAI_API_KEY missing" in result.output
    assert "sk-ant-do-not-print" not in result.output


@pytest.mark.e2e
def test_smoke_command_builds_and_runs_the_package(tmp_path):
    result = runner.invoke(
        app,
        [
            "smoke",
            "--out",
            str(tmp_path / "smoke"),
            "--table-format",
            "parquet",
            "--launcher",
            "python",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "ok    python launcher (parquet): 3 rows read back" in result.output
