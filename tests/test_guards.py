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


SRC = REPO_ROOT / "src" / "dma"
# The agent must stay source-agnostic: no Yelp name or Yelp field name in shipped code (ADR-0014).
_YELP_NAMES = re.compile(r"yelp|business_id|review_count|is_open", re.IGNORECASE)


def yelp_name_violations(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root.parent)}:{line_no}: {match.group(0)}"
        for path in sorted(root.rglob("*.py"))
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if (match := _YELP_NAMES.search(line))
    ]


@pytest.mark.unit
def test_no_yelp_names_in_src():
    assert yelp_name_violations(SRC) == []


@pytest.mark.unit
def test_the_yelp_name_guard_flags_names_and_fields(tmp_path):
    root = tmp_path / "dma"
    root.mkdir()
    (root / "a.py").write_text('PLACEHOLDER = "YELP reviews"\nok = "orders"\n')
    (root / "b.py").write_text("key = 'Business_ID'\n")
    (root / "c.py").write_text("x = 1\n")
    assert yelp_name_violations(root) == ["dma/a.py:1: YELP", "dma/b.py:1: Business_ID"]


UI = REPO_ROOT / "src" / "dma" / "ui"
# The UI reaches the rest of dma only through the service and the spec models (ADR-0013).
_UI_ALLOWED_DMA = ("dma.service", "dma.spec", "dma.ui")
_UI_ALLOWED_THIRD_PARTY = {"streamlit"}


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    modules = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                modules.append((node.lineno, "<relative import>"))
            elif node.module == "dma":
                modules += [(node.lineno, f"dma.{alias.name}") for alias in node.names]
            elif node.module:
                modules.append((node.lineno, node.module))
    return modules


def _ui_import_allowed(module: str) -> bool:
    root = module.split(".")[0]
    if root == "dma":
        return any(module == m or module.startswith(m + ".") for m in _UI_ALLOWED_DMA)
    return root in _UI_ALLOWED_THIRD_PARTY or root in sys.stdlib_module_names


@pytest.mark.unit
def test_ui_imports_only_the_service_and_spec_modules():
    files = sorted(UI.rglob("*.py"))
    assert files, f"no UI modules under {UI}"
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{line} imports {module}"
        for path in files
        for line, module in _imported_modules(path)
        if not _ui_import_allowed(module)
    ]
    assert not offenders, "\n".join(offenders)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("module", "allowed"),
    [
        ("dma.service", True),
        ("dma.service.models", True),
        ("dma.spec.model", True),
        ("streamlit", True),
        ("pathlib", True),
        ("dma.workspace", False),
        ("dma.runtime.reader", False),
        ("dma.services", False),
        ("pyspark.sql", False),
        ("pandas", False),
        ("<relative import>", False),
    ],
)
def test_the_ui_import_rule(module, allowed):
    assert _ui_import_allowed(module) is allowed


@pytest.mark.unit
def test_the_ui_process_does_not_load_spark():
    """The service and spec modules must import without pyspark (ADR-0003: no JVM in the UI)."""
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, dma.service, dma.spec; "
            "print(sorted({m.split('.')[0] for m in sys.modules} & {'pyspark', 'py4j', 'delta'}))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip() == "[]"


# --- Prompts never read the evaluation suite (ADR-0014, ADR-0021) ---------------------------

PROMPTS = SRC / "llm" / "prompts"
# Prompts render with a loader that refuses every file (tests/test_llm_prompts.py); this also
# keeps references to the suite out of the prompt text itself.
_EVAL_REFERENCE = re.compile(r"\beval/|golden_records", re.IGNORECASE)


def prompt_eval_violations(root: Path) -> list[str]:
    return [
        str(path.relative_to(root))
        for path in sorted(root.rglob("*"))
        if path.is_file() and _EVAL_REFERENCE.search(path.read_text(encoding="utf-8"))
    ]


@pytest.mark.unit
def test_no_prompt_refers_to_the_evaluation_suite():
    assert PROMPTS.is_dir()
    assert prompt_eval_violations(PROMPTS) == []


@pytest.mark.unit
def test_the_prompt_eval_guard_flags_a_reference(tmp_path):
    (tmp_path / "frame").mkdir()
    (tmp_path / "frame" / "v1.md").write_text("See eval/yelp/reference.yaml\n")
    (tmp_path / "frame" / "v2.md").write_text("Use the golden_records.\n")
    (tmp_path / "frame" / "v3.md").write_text("Evaluate the medieval/ source.\n")
    assert prompt_eval_violations(tmp_path) == ["frame/v1.md", "frame/v2.md"]
