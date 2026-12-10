"""Gold: aggregates over published silver. Generated from spec v1; do not edit.

Each gold table is a plan of plain values; `dma_runtime.aggregate.build_table` reads its source
entity's published silver, left-joins its one dimension entity's (many-to-one) when it has a
join, applies the filters (ANDed, before aggregation), groups by the grain and computes the
measures, then judges the join row-count, grain and control-total fail rules.
"""

from __future__ import annotations

from dma_runtime import aggregate

TABLES: tuple[str, ...] = ("open_business_by_state",)

PLANS: dict[str, aggregate.GoldPlan] = {
    # open_business_by_state  from business: Open businesses per state: how many, their reviews and their average stars.
    "open_business_by_state": aggregate.GoldPlan(
        name="open_business_by_state",
        source="business",
        filters=(aggregate.Filter("business.is_open", "eq", True),),
        group_by=(("business.state", "state"),),
        measures=(
            aggregate.Measure("businesses", "count", None),
            aggregate.Measure("total_reviews", "sum", "business.review_count"),
            aggregate.Measure("avg_stars", "avg", "business.stars"),
        ),
    ),
}
