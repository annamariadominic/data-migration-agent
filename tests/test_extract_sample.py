"""scripts/extract_sample.py, run as a command (ADR-0015)."""

import hashlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "extract_sample.py"


def _config(where: Path, data_dir: str) -> Path:
    text, swaps = re.subn(
        r"^data_dir:.*$", f"data_dir: {data_dir}", (REPO_ROOT / "dma.yaml").read_text(), flags=re.M
    )
    assert swaps == 1, "dma.yaml has no single top-level data_dir line to point at a temp folder"
    path = where / "dma.yaml"
    path.write_text(text)
    return path


def _input(where: Path, n: int) -> Path:
    path = where / "business.json"
    path.write_text("".join(f'{{"business_id": "b{i:05d}"}}\n' for i in range(n)))
    return path


def _extract(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, cwd=cwd
    )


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


def _git_repo(path: Path, ignore: str | None) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if ignore:
        (path / ".gitignore").write_text(ignore + "\n")
    return path


@pytest.mark.unit
def test_refuses_a_data_dir_that_git_would_track(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore=None)
    config = _config(repo, "data")
    source = _input(tmp_path, 50)

    proc = _extract(str(source), "--config", str(config), "--size", "10")

    assert proc.returncode != 0
    assert "would be tracked by git" in proc.stderr
    assert not (repo / "data").exists()


@pytest.mark.unit
def test_allows_a_gitignored_data_dir_inside_a_repo(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore="data/")
    config = _config(repo, "data")
    source = _input(tmp_path, 50)

    proc = _extract(str(source), "--config", str(config), "--size", "10")

    assert proc.returncode == 0, proc.stderr
    assert (repo / "data" / "samples" / "business.sample10.seed42.jsonl").exists()


@pytest.mark.unit
def test_refuses_when_only_the_sha256_would_be_tracked(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore="*.jsonl")
    config = _config(repo, "data")
    source = _input(tmp_path, 50)

    proc = _extract(str(source), "--config", str(config), "--size", "10")

    assert proc.returncode != 0
    assert ".sha256" in proc.stderr and "would be tracked by git" in proc.stderr
    assert not (repo / "data").exists()


@pytest.mark.unit
def test_without_config_it_uses_the_repo_dma_yaml_from_any_folder(tmp_path):
    from dma.config import load_config

    source = tmp_path / "extract_sample_cwd_probe.json"
    source.write_text("".join(f'{{"n": {i}}}\n' for i in range(20)))
    data_dir = load_config(REPO_ROOT / "dma.yaml", env_file=None).config.data_dir
    sample = data_dir / "samples" / "extract_sample_cwd_probe.sample5.seed42.jsonl"
    checksum = sample.with_name(sample.name + ".sha256")
    try:
        proc = _extract(str(source), "--size", "5", cwd=tmp_path)

        assert proc.returncode == 0, proc.stderr
        assert len(sample.read_text().splitlines()) == 5
    finally:
        sample.unlink(missing_ok=True)
        checksum.unlink(missing_ok=True)


def _existing_sample(repo: Path) -> Path:
    sample = repo / "data" / "samples" / "business.sample10.seed42.jsonl"
    sample.parent.mkdir(parents=True)
    sample.write_text("old\n")
    (sample.parent / (sample.name + ".sha256")).write_text("old\n")
    return sample


@pytest.mark.unit
def test_refuses_to_overwrite_an_existing_sample_that_git_would_track(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore=None)
    sample = _existing_sample(repo)

    proc = _extract(
        str(_input(tmp_path, 50)), "--config", str(_config(repo, "data")), "--size", "10"
    )

    assert proc.returncode != 0 and "would be tracked by git" in proc.stderr
    assert sample.read_text() == "old\n"


@pytest.mark.unit
def test_refuses_an_existing_sample_already_tracked_even_if_now_ignored(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore="data/")
    sample = _existing_sample(repo)
    subprocess.run(["git", "-C", str(repo), "add", "-f", str(sample)], check=True)

    proc = _extract(
        str(_input(tmp_path, 50)), "--config", str(_config(repo, "data")), "--size", "10"
    )

    assert proc.returncode != 0 and "would be tracked by git" in proc.stderr
    assert sample.read_text() == "old\n"


@pytest.mark.unit
def test_overwrites_an_existing_ignored_sample(tmp_path):
    repo = _git_repo(tmp_path / "repo", ignore="data/")
    sample = _existing_sample(repo)

    proc = _extract(
        str(_input(tmp_path, 50)), "--config", str(_config(repo, "data")), "--size", "10"
    )

    assert proc.returncode == 0, proc.stderr
    assert sample.read_text() != "old\n"
