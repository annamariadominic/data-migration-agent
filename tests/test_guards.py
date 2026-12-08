"""Principle guards (ADR-0014)."""

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME = REPO_ROOT / "src" / "dma" / "runtime"

# The runtime is vendored into generated packages, which ship pyspark and delta-spark (ADR-0002).
# `delta` is delta-spark's Python helper (configure_spark_with_delta_pip, ADR-0003).
_ALLOWED_THIRD_PARTY = {"pyspark", "delta"}


def _imported_roots(path: Path) -> list[tuple[int, str]]:
    roots = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            roots += [(node.lineno, alias.name.split(".")[0]) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.append((node.lineno, node.module.split(".")[0]))
    return roots


@pytest.mark.unit
def test_runtime_imports_only_pyspark_delta_and_the_standard_library():
    allowed = set(sys.stdlib_module_names) | _ALLOWED_THIRD_PARTY
    offenders = [
        f"{path.relative_to(RUNTIME)}:{line} imports {root}"
        for path in sorted(RUNTIME.rglob("*.py"))
        for line, root in _imported_roots(path)
        if root not in allowed
    ]
    assert offenders == [], "runtime must stay vendorable; use relative imports for its own modules"


# --- Yelp data never enters git (ADR-0014, ADR-0021, spec: data hygiene) ---------------------


# A real Yelp business_id is 22 URL-safe base64 characters. Matches JSON (also escaped inside a
# cassette string) and YAML. Synthetic fixture ids start with "fx_" and are always allowed.
_YELP_ID = re.compile(
    r"""business_id\\?["']?\s*:\s*\\?["']?(?!fx_)([A-Za-z0-9_-]{22})(?![A-Za-z0-9_-])"""
)


def yelp_data_violations(repo: Path, data_dir: Path) -> list[str]:
    """Tracked files that look like Yelp-derived data: anything under data_dir, sample files,
    Yelp golden records or cassettes, or any file holding a real-looking Yelp business_id."""
    tracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, text=True, check=True
    ).stdout.split("\0")
    problems = []
    data_dir = data_dir.resolve()
    for rel in filter(None, tracked):
        path = (repo / rel).resolve()
        parts = Path(rel).parts
        name = parts[-1]
        if path.is_relative_to(data_dir):
            problems.append(f"{rel}: inside data_dir")
        elif "samples" in parts[:-1] or ".sample" in name:
            problems.append(f"{rel}: a sample file")
        elif "yelp" in parts[:-1] and (name.startswith("golden_records") or "cassette" in rel):
            problems.append(f"{rel}: Yelp golden records or cassettes belong in data_dir")
        elif path.is_file() and path.stat().st_size < 50_000_000:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if match := _YELP_ID.search(text):
                problems.append(f"{rel}: holds a real-looking Yelp business_id {match.group(1)}")
    return problems


@pytest.mark.unit
def test_no_yelp_derived_file_is_tracked_by_git():
    from dma.config import load_config

    data_dir = load_config(REPO_ROOT / "dma.yaml", env_file=None).config.data_dir

    assert yelp_data_violations(REPO_ROOT, data_dir) == []


@pytest.mark.unit
def test_the_yelp_guard_flags_each_kind_of_leak(tmp_path):
    repo = tmp_path / "repo"
    fake_id = "Zz9" * 7 + "Q"  # 22 chars, built at runtime so this file never holds one
    files = {
        "data/raw/business.json": "{}",
        "notes/samples/b.jsonl": "{}",
        "exports/business.sample2000.seed42.jsonl": "{}",
        "eval/yelp/golden_records.yaml": "records: []",
        "tests/cassettes/yelp/l2.json": "{}",
        "eval/yelp/reference.yaml": f"business_id: {fake_id}\n",
        "tests/cassettes/fixture/l4.json": '{"text": "{\\"business_id\\": \\"' + fake_id + '\\"}"}',
        "examples/fixtures/ok.jsonl": '{"business_id": "fx_biz_0001"}\n',
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)

    flagged = {p.split(":")[0] for p in yelp_data_violations(repo, repo / "data")}

    assert flagged == set(files) - {"examples/fixtures/ok.jsonl"}
