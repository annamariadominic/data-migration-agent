"""The gold validator at P0-core (contract F, ADR-0011): references, aggregation types, filter
value casts, the many-to-one join and, for L3, citations and key uniqueness on the sample."""

import pytest

from dma.spec.gold import GoldTable
from dma.spec.gold_checks import gold_findings
from dma.spec.models import Entity

pytestmark = pytest.mark.unit


def _entity(name, columns, key, foreign_keys=()):
    return Entity.model_validate(
        {
            "name": name,
            "row_source": {"kind": "root"},
            "primary_key": key,
            "columns": [{"name": c, "type": t} for c, t in columns],
            "foreign_keys": list(foreign_keys),
        }
    )


BUSINESS = _entity(
    "business",
    [
        ("business_id", "string"),
        ("state", "string"),
        ("stars", "double"),
        ("opened", "date"),
        ("tags", "array<string>"),
    ],
    ["business_id"],
)
CATEGORY = _entity(
    "business_category",
    [("business_id", "string"), ("category", "string"), ("rank", "int")],
    ["business_id", "category"],
    [
        {
            "name": "fk_business",
            "columns": ["business_id"],
            "ref_entity": "business",
            "ref_columns": ["business_id"],
        }
    ],
)
ENTITIES = (BUSINESS, CATEGORY)
JOIN = {
    "to": "business",
    "on": [["business_id", "business_id"]],
    "relationship_ref": "business_category.fk_business",
}


def _table(**changes):
    table = {
        "name": "categories_by_state",
        "serves_questions": ["q-001"],
        "source": "business_category",
        "join": JOIN,
        "filters": [
            {"column": "business.state", "op": "in", "value": ["AZ", "NV"]},
            {"column": "business.stars", "op": "is_not_null"},
        ],
        "group_by": [{"column": "business.state"}],
        "measures": [
            {"name": "businesses", "agg": "count_distinct", "column": "business.business_id"},
            {"name": "first_opened", "agg": "min", "column": "business.opened"},
            {"name": "top_rank", "agg": "max", "column": "business_category.rank"},
            {"name": "rows", "agg": "count"},
        ],
    }
    table.update(changes)
    return GoldTable.model_validate(table)


def test_a_joined_p0_core_table_is_sound():
    assert gold_findings(_table(), ENTITIES) == []
    assert (
        gold_findings(_table(), ENTITIES, questions={"q-001"}, unique_on_sample={"business"}) == []
    )


@pytest.mark.parametrize(
    ("changes", "finding"),
    [
        (
            {"join": {**JOIN, "relationship_ref": "business_category.fk_nope"}},
            "relationship_ref business_category.fk_nope is not a foreign key from "
            "business_category to business; declared: business_category.fk_business",
        ),
        (
            {"join": {**JOIN, "on": [["category", "business_id"]]}},
            "on must pair business_id with business_id",
        ),
        ({"join": {**JOIN, "to": "nowhere"}}, "join: nowhere is not an entity"),
        (
            {"join": {**JOIN, "to": "business_category"}},
            "business_category cannot join to itself",
        ),
        (
            {"join": None},
            "business.state is not a column of business_category",
        ),
        (
            {"measures": [{"name": "s", "agg": "sum", "column": "business.state"}]},
            "measure s: sum needs a numeric column; business.state is string",
        ),
        (
            {"measures": [{"name": "m", "agg": "max", "column": "business.tags"}]},
            "measure m: max needs a number, text, boolean, date or timestamp column",
        ),
        (
            {"measures": [{"name": "d", "agg": "count_distinct", "column": "business.tags"}]},
            "count_distinct needs a column that is not an array",
        ),
        (
            {"filters": [{"column": "business.stars", "op": "in", "value": [4, "high"]}]},
            "filter on business.stars: a double column compares with a number",
        ),
        (
            {"filters": [{"column": "business.opened", "op": "ge", "value": "2026-13-01"}]},
            "'2026-13-01' is not an ISO date",
        ),
        ({"name": "business"}, "business is already a table name"),
        ({"source": "review"}, "source review is not an entity"),
    ],
)
def test_tables_that_cannot_run_are_refused(changes, finding):
    findings = gold_findings(_table(**changes), ENTITIES)
    assert any(finding in f for f in findings), findings


def test_a_join_must_use_the_dimensions_whole_primary_key():
    category_dim = CATEGORY.model_copy(update={"foreign_keys": ()})
    fact = _entity(
        "listing",
        [("business_id", "string")],
        ["business_id"],
        [
            {
                "name": "fk_category",
                "columns": ["business_id"],
                "ref_entity": "business_category",
                "ref_columns": ["business_id"],
            }
        ],
    )
    table = _table(
        source="listing",
        join={
            "to": "business_category",
            "on": [["business_id", "business_id"]],
            "relationship_ref": "listing.fk_category",
        },
        filters=[],
        group_by=[],
        measures=[{"name": "rows", "agg": "count"}],
    )
    (finding,) = gold_findings(table, (BUSINESS, category_dim, fact))
    assert "many-to-one only on business_category's whole primary key" in finding


def test_l3_tables_must_cite_confirmed_questions_and_join_keys_unique_on_the_sample():
    findings = gold_findings(
        _table(serves_questions=[]), ENTITIES, questions={"q-001"}, unique_on_sample=set()
    )
    assert findings == [
        "it cites no question; serves_questions names the ones it answers",
        "join: business's primary key was not unique on the validation sample, so the join "
        "could multiply rows",
    ]
    findings = gold_findings(_table(serves_questions=["q-009"]), ENTITIES, questions={"q-001"})
    assert findings == ["q-009 is not a confirmed question"]
