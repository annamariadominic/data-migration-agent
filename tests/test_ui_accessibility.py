"""Every data display and chart in the app names its takeaway for screen readers."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

UI = Path(__file__).resolve().parents[1] / "src" / "dma" / "ui"
NAMED = {
    "dataframe", "table", "data_editor", "echarts_chart", "line_chart", "bar_chart",
    "area_chart", "scatter_chart", "altair_chart", "vega_lite_chart", "plotly_chart",
    "image", "pyplot", "map",
}  # fmt: skip


def _unnamed() -> list[str]:
    missing = []
    for path in sorted(UI.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in NAMED
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "st"
            ):
                alt = next((k.value for k in node.keywords if k.arg == "alt"), None)
                if not (isinstance(alt, ast.Constant) and str(alt.value).strip()) and not (
                    alt is not None and not isinstance(alt, ast.Constant)
                ):
                    missing.append(f"{path.relative_to(UI)}:{node.lineno} st.{node.func.attr}")
    return missing


def test_every_data_display_and_chart_has_alt_text():
    assert _unnamed() == []
