"""Gold: aggregates over published silver. Generated from spec v1; do not edit.

This spec declares no gold tables; gold tables are generated from #10 on.
"""

from __future__ import annotations

from pyspark.sql import DataFrame

TABLES: tuple[str, ...] = ()


def build_gold(silver: dict[str, DataFrame]) -> dict[str, DataFrame]:
    return {}
