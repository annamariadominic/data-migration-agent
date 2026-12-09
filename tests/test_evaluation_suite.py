"""The committed reference evaluation suite (issue #15, ADR-0021) as it is frozen in `eval/`:
it loads, its files agree with each other and with their freeze record, its benchmark
prerequisites agree with its labels, and the reference design with those prerequisites passes
the real readiness and code-generation gates against a compatible contract for each profile.
Passing Pydantic validation alone does not make a spec executable; these gates do."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from dma.codegen import generate_package
from dma.config import load_config
from dma.evaluation.benchmark import executable_spec, load_prerequisites, prerequisite_findings
from dma.evaluation.freeze import FreezeError, load_freeze, verify_freeze
from dma.evaluation.reference import ReferenceSuite, load_golden, load_suite
from dma.jobs.infer_schema import ContractField as InferredField
from dma.jobs.infer_schema import contract_fields, schema_fingerprint
from dma.runtime.reader import SourceFile, file_sha256, read_jsonl
from dma.service.models import Batch, BatchFile, ContractField, SourceContract
from dma.service.readiness import readiness_findings
from dma.spec.models import MigrationSpec, Source
from dma.workspace import Workspace

REPO = Path(__file__).resolve().parents[1]
SUITE_DIR = REPO / "eval" / "yelp"
FREEZE = SUITE_DIR / "freeze.json"
FIXTURE_GOLDEN = REPO / "eval" / "fixtures" / "golden_records.yaml"
PREREQUISITES = SUITE_DIR / "benchmark_prerequisites.yaml"
FIXTURE = REPO / "examples" / "fixtures" / "yelp_like_50.jsonl"
ALSO_FROZEN = [str(p.relative_to(REPO)) for p in (FIXTURE_GOLDEN, PREREQUISITES)]


def _suite() -> ReferenceSuite:
    return load_suite(SUITE_DIR)


def _prerequisites():
    return load_prerequisites(PREREQUISITES.read_text(encoding="utf-8"))


@pytest.mark.unit
def test_the_committed_suite_has_no_cross_file_findings():
    assert _suite().findings([load_golden(FIXTURE_GOLDEN)]) == []


@pytest.mark.unit
def test_the_committed_files_match_their_freeze_record():
    record = verify_freeze(REPO, FREEZE, also_required=ALSO_FROZEN)
    assert set(record.committed_files) == {
        str(p.relative_to(REPO)) for p in [*SUITE_DIR.iterdir(), FIXTURE_GOLDEN] if p != FREEZE
    }


@pytest.mark.unit
def test_the_local_golden_records_and_sample_match_the_freeze_when_present():
    """The Yelp golden records and sample stay out of git (ADR-0014); checked where they are:
    the configured data dir, or DMA_EVAL_DATA_DIR."""
    configured = load_config(REPO / "dma.yaml", env_file=None).config.data_dir
    data_dir = Path(os.environ.get("DMA_EVAL_DATA_DIR", configured))  # e.g. from a worktree
    record = load_freeze(FREEZE)
    golden = data_dir / record.golden_records.path.removeprefix("<data_dir>/")
    sample = data_dir / "samples" / record.source_sample.file
    if not (golden.is_file() and sample.is_file()):
        pytest.skip("the local Yelp golden records or sample are not in this checkout's data dir")
    verify_freeze(
        REPO, FREEZE, also_required=ALSO_FROZEN, data_dir=data_dir, sample_dir=sample.parent
    )
    local = load_golden(golden)
    assert len(local.records) == record.golden_records.records
    assert local.source_file_sha256 == record.source_sample.sha256
    assert _suite().findings([local]) == []


@pytest.mark.unit
def test_an_edited_frozen_file_fails_verification(tmp_path):
    for rel in [*ALSO_FROZEN, *(str(p.relative_to(REPO)) for p in SUITE_DIR.iterdir())]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes((REPO / rel).read_bytes())
    copy = tmp_path / FREEZE.relative_to(REPO)
    verify_freeze(tmp_path, copy, also_required=ALSO_FROZEN)
    faults = tmp_path / "eval" / "yelp" / "faults.yaml"
    faults.write_text(faults.read_text() + "\n")
    with pytest.raises(FreezeError, match="faults.yaml: sha256"):
        verify_freeze(tmp_path, copy, also_required=ALSO_FROZEN)
    faults.unlink()
    (tmp_path / "eval" / "yelp" / "extra.yaml").write_text("x: 1\n")
    with pytest.raises(FreezeError, match=r"faults.yaml: missing.*extra.yaml: in a frozen folder"):
        verify_freeze(tmp_path, copy, also_required=ALSO_FROZEN)
    with pytest.raises(FreezeError, match="golden_records.yaml: missing"):
        verify_freeze(REPO, FREEZE, also_required=ALSO_FROZEN, data_dir=tmp_path / "nowhere")


@pytest.mark.unit
def test_the_benchmark_prerequisites_agree_with_the_labels():
    assert prerequisite_findings(_suite(), _prerequisites()) == []


@pytest.mark.unit
def test_prerequisite_findings_catch_a_chain_that_breaks_its_label():
    pre = _prerequisites()
    ids = {m.id: m for m in _suite().mappings.mappings}
    identity = next(i for i, m in ids.items() if m.transform_class == ("identity",))
    trimmed = next(i for i, m in ids.items() if "trim" in m.transform_class)
    broken = pre.model_copy(
        update={"chains": {**pre.chains, identity: pre.chains[trimmed], trimmed: ()}, "rules": ()}
    )
    found = prerequisite_findings(_suite(), broken)
    assert any(f.startswith(f"{identity}: chain") for f in found)
    assert any(f.startswith(f"{trimmed}: chain") for f in found)
    assert any("no not_null rule" in f for f in found)


# --- readiness and code generation ------------------------------------------------------------

# The frozen sample's contract (batch of the 2000-record sample), as far as the suite reads it.
SAMPLE_SCHEMA = {
    "type": "struct",
    "fields": [
        {"name": n, "type": t, "nullable": True, "metadata": {}}
        for n, t in [
            ("address", "string"),
            (
                "attributes",
                {
                    "type": "struct",
                    "fields": [
                        {"name": a, "type": "string", "nullable": True, "metadata": {}}
                        for a in (
                            "Alcohol",
                            "Ambience",
                            "BusinessParking",
                            "OutdoorSeating",
                            "RestaurantsDelivery",
                            "RestaurantsPriceRange2",
                            "WiFi",
                        )
                    ],
                },
            ),
            ("business_id", "string"),
            ("categories", "string"),
            ("city", "string"),
            ("is_open", "long"),
            ("latitude", "double"),
            ("longitude", "double"),
            ("name", "string"),
            ("postal_code", "string"),
            ("review_count", "long"),
            ("stars", "double"),
            ("state", "string"),
        ]
    ],
}


def _contract(spark_schema: dict, inferred: list[InferredField], records: int, errors: int):
    fingerprint = schema_fingerprint(inferred)
    fields = [ContractField(path=f.path, type=f.type, all_null=f.all_null) for f in inferred]
    batch = Batch(
        migration_id="m",
        batch_id="b",
        record_format="jsonl",
        files=(BatchFile(path="s.jsonl", size=1, sha256="0" * 64, mtime_ns=0, origin="copied"),),
        record_count=records + errors,
        parse_error_count=errors,
        created_at=datetime.now(UTC),
    )
    contract = SourceContract(
        batch_id="b",
        spark_schema=spark_schema,
        fields=tuple(fields),
        schema_fingerprint=fingerprint,
        parseable_records=records,
        parse_error_records=errors,
    )
    source = Source(source_id="s", contract_id="b", schema_fingerprint=fingerprint)
    return batch, contract, source


def _holding_values(schema) -> list[InferredField]:
    """Contract fields of `schema`, every path holding a value (as in the frozen sample)."""
    return [
        InferredField(path=f.path, type=f.type, all_null=False)
        for f in contract_fields(schema, set())
    ]


def _gates(profile: str, batch, contract, source) -> MigrationSpec:
    spec = executable_spec(_suite(), _prerequisites(), profile, source=source)
    assert readiness_findings(spec, batch=batch, contract=contract, source_id="s") == []
    package = generate_package(spec, contract.spark_schema)
    for name, data in package.items():
        if name.endswith(".py"):
            compile(data, name, "exec")
    return spec


@pytest.mark.unit
def test_the_sample_profile_passes_readiness_and_codegen():
    from pyspark.sql.types import StructType

    fields = _holding_values(StructType.fromJson(SAMPLE_SCHEMA))
    spec = _gates("sample", *_contract(SAMPLE_SCHEMA, fields, 2000, 0))
    labelled = [m for m in _suite().mappings.mappings if not m.no_match]
    assert len(spec.mappings) == len(labelled)
    assert all(m.unsupported is None for m in spec.mappings)
    assert {r.rule_id for r in spec.rules} == {r.rule_id for r in _prerequisites().rules}


@pytest.mark.unit
def test_without_the_profile_the_fixture_is_not_ready():
    """The fixture holds a number as a string and lacks four attributes: the sample's chains do
    not fit it, which is why its profile exists."""
    from pyspark.sql.types import StructType

    schema = json.loads(json.dumps(SAMPLE_SCHEMA))
    review_count = next(f for f in schema["fields"] if f["name"] == "review_count")
    review_count["type"] = "string"
    fields = _holding_values(StructType.fromJson(schema))
    batch, contract, source = _contract(schema, fields, 50, 0)
    spec = executable_spec(_suite(), _prerequisites(), "sample", source=source)
    found = readiness_findings(spec, batch=batch, contract=contract, source_id="s")
    assert found and any("review_count" in f for f in found)


@pytest.mark.spark
def test_the_fixture_profile_passes_readiness_and_codegen_on_the_inferred_contract(spark, tmp_path):
    from dma.jobs.infer_schema import infer_contract

    source_file = SourceFile(path=FIXTURE, relative="f.jsonl", sha256=file_sha256(FIXTURE))
    Workspace.write_landing(read_jsonl([source_file], source_id="t"), tmp_path / "landing")
    inferred = infer_contract(spark, tmp_path / "landing")
    fields = [InferredField(**f) for f in inferred["fields"]]
    batch, contract, source = _contract(
        inferred["spark_schema"],
        fields,
        inferred["parseable_records"],
        inferred["parse_error_records"],
    )
    spec = _gates("fixture", batch, contract, source)
    unsupported = {m.mapping_id for m in spec.mappings if m.unsupported}
    profile = _prerequisites().profiles["fixture"]
    assert unsupported == {"m-" + i.removeprefix("rm-") for i in profile.unsupported}


@pytest.mark.unit
def test_the_prerequisites_file_is_plain_yaml_of_the_model():
    data = yaml.safe_load(PREREQUISITES.read_text(encoding="utf-8"))
    assert set(data) == {"version", "chains", "rules", "profiles"}
