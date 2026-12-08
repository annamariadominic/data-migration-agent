"""scripts/extract_sample.py, run as a command (ADR-0015)."""

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "extract_sample.py"


def _config(where: Path, data_dir: str) -> Path:
    text = (REPO_ROOT / "dma.yaml").read_text().replace("data_dir: data ", f"data_dir: {data_dir} ")
    path = where / "dma.yaml"
    path.write_text(text)
    return path


def _input(where: Path, n: int) -> Path:
    path = where / "business.json"
    path.write_text("".join(f'{{"business_id": "b{i:05d}"}}\n' for i in range(n)))
    return path


def _extract(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


@pytest.mark.unit
def test_writes_a_seeded_sample_and_its_sha256_under_data_dir(tmp_path):
    config = _config(tmp_path, str(tmp_path / "datadir"))
    source = _input(tmp_path, 500)

    proc = _extract(str(source), "--config", str(config), "--size", "40")

    assert proc.returncode == 0, proc.stderr
    sample = tmp_path / "datadir" / "samples" / "business.sample40.seed42.jsonl"
    lines = sample.read_text().splitlines()
    source_lines = source.read_text().splitlines()
    assert len(lines) == 40
    assert lines == [line for line in source_lines if line in set(lines)], "kept in source order"
    digest = hashlib.sha256(sample.read_bytes()).hexdigest()
    assert (sample.parent / (sample.name + ".sha256")).read_text() == f"{digest}  {sample.name}\n"


@pytest.mark.unit
def test_defaults_come_from_config_and_the_same_seed_gives_the_same_bytes(tmp_path):
    config = _config(tmp_path, str(tmp_path / "datadir"))
    source = _input(tmp_path, 3000)
    sample = tmp_path / "datadir" / "samples" / "business.sample2000.seed42.jsonl"

    assert _extract(str(source), "--config", str(config)).returncode == 0
    first = sample.read_bytes()
    assert _extract(str(source), "--config", str(config)).returncode == 0
    assert _extract(str(source), "--config", str(config), "--seed", "7").returncode == 0

    assert len(first.splitlines()) == 2000
    assert sample.read_bytes() == first
    other = sample.with_name("business.sample2000.seed7.jsonl").read_bytes()
    assert other != first


@pytest.mark.unit
def test_a_small_input_is_kept_whole(tmp_path):
    config = _config(tmp_path, str(tmp_path / "datadir"))
    source = _input(tmp_path, 12)

    assert _extract(str(source), "--config", str(config), "--size", "40").returncode == 0

    sample = tmp_path / "datadir" / "samples" / "business.sample40.seed42.jsonl"
    assert sample.read_text() == source.read_text()


def _git_repo(path: Path, ignore_data: bool) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if ignore_data:
        (path / ".gitignore").write_text("data/\n")
    return path


@pytest.mark.unit
def test_refuses_a_data_dir_that_git_would_track(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore_data=False)
    config = _config(repo, "data")
    source = _input(tmp_path, 50)

    proc = _extract(str(source), "--config", str(config), "--size", "10")

    assert proc.returncode != 0
    assert "would be tracked by git" in proc.stderr
    assert not (repo / "data").exists()


@pytest.mark.unit
def test_allows_a_gitignored_data_dir_inside_a_repo(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore_data=True)
    config = _config(repo, "data")
    source = _input(tmp_path, 50)

    proc = _extract(str(source), "--config", str(config), "--size", "10")

    assert proc.returncode == 0, proc.stderr
    assert (repo / "data" / "samples" / "business.sample10.seed42.jsonl").exists()
