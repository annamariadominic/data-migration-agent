"""E2E: the smoke package runs standalone through both launch paths (ADR-0003)."""

import pytest

from dma.smoke import build_smoke_package, run_smoke_package


@pytest.mark.e2e
@pytest.mark.parametrize("table_format", ["delta", "parquet"])
def test_python_launch_from_another_working_directory(tmp_path, table_format):
    package = build_smoke_package(tmp_path / "pkg", table_format=table_format)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    outcome = run_smoke_package(package, launcher="python", cwd=elsewhere)

    assert outcome.ok, outcome.stderr_tail
    assert outcome.result == {
        "table_format": table_format,
        "rows_read_back": 3,
        "udf_values": ["A", "B", "C"],
    }
    marker = "_delta_log" if table_format == "delta" else "_SUCCESS"
    assert (package / "output" / "smoke_table" / marker).exists()


@pytest.mark.e2e
def test_run_sh_launch_with_spark_submit(tmp_path):
    package = build_smoke_package(tmp_path / "pkg", table_format="delta")

    outcome = run_smoke_package(package, launcher="spark-submit")

    assert outcome.ok, outcome.stderr_tail
    assert outcome.result is not None and outcome.result["rows_read_back"] == 3
    assert (package / "output" / "smoke_table" / "_delta_log").exists()


@pytest.mark.unit
def test_smoke_package_vendors_the_runtime_without_the_app(tmp_path):
    package = build_smoke_package(tmp_path / "pkg", table_format="delta")

    assert (package / "dma_runtime" / "session.py").exists()
    assert (package / "dma_runtime" / "VERSION").read_text().startswith("runtime ")
    sources = "\n".join(p.read_text() for p in package.rglob("*.py"))
    assert "import dma\n" not in sources and "from dma." not in sources
    assert "pyspark==4.0.1" in (package / "requirements.txt").read_text()


@pytest.mark.unit
def test_building_refuses_to_replace_an_unrelated_folder(tmp_path):
    target = tmp_path / "mine"
    target.mkdir()
    (target / "sentinel.txt").write_text("keep me")

    with pytest.raises(FileExistsError, match="not a smoke package"):
        build_smoke_package(target)
    assert (target / "sentinel.txt").read_text() == "keep me"


@pytest.mark.unit
def test_building_replaces_an_earlier_smoke_package_or_fills_an_empty_folder(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert (build_smoke_package(empty) / "run_pipeline.py").is_file()

    package = build_smoke_package(tmp_path / "pkg")
    (package / "output").mkdir()
    (package / "output" / "stale.txt").write_text("old run")
    build_smoke_package(package)
    assert not (package / "output" / "stale.txt").exists()
    assert (package / "run_pipeline.py").is_file()


@pytest.mark.unit
def test_building_refuses_a_file_in_the_way(tmp_path):
    target = tmp_path / "file"
    target.write_text("keep me")
    with pytest.raises(FileExistsError):
        build_smoke_package(target)
    assert target.read_text() == "keep me"
