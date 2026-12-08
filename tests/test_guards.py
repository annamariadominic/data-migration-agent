"""Principle guards (ADR-0014)."""

import ast
import sys
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / "src" / "dma" / "runtime"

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
