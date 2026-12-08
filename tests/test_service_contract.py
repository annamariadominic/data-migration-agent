"""Registering a batch infers its source contract in a Spark subprocess (ADR-0003)."""

from __future__ import annotations

from pathlib import Path

import pytest

from dma.service import ContractInferenceFailed, Upload
from dma.service.batches import run_infer_schema

pytestmark = pytest.mark.spark

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "fixtures" / "generic_nested_20.jsonl"


def test_registration_writes_the_contract_into_the_batch_folder(service):
    m = service.create_migration("contract")
    data = FIXTURE.read_bytes() + b"{'single_quoted': 1}\n"
    batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=data)])

    assert (service.workspace.batch_dir(m.migration_id, batch.batch_id) / "contract.json").is_file()
    contract = service.get_contract(m.migration_id, batch.batch_id)
    assert contract.batch_id == batch.batch_id
    assert contract.parseable_records == 20 and contract.parse_error_records == 1
    assert len(contract.schema_fingerprint) == 16
    paths = {f.path: f for f in contract.fields}
    assert paths["items[].tags[]"].type == "string"
    assert paths["notes"].all_null and not paths["status"].all_null
    assert "single_quoted" not in paths
    assert contract.spark_schema["type"] == "struct"


def test_rerunning_inference_in_a_new_process_gives_the_same_fingerprint(service):
    fingerprints = set()
    for name in ("first", "second"):  # separate migrations: separate batches, separate JVMs
        m = service.create_migration(name)
        batch = service.register_files(m.migration_id, [FIXTURE])
        fingerprints.add(service.get_contract(m.migration_id, batch.batch_id).schema_fingerprint)
    assert len(fingerprints) == 1


def test_a_failed_inference_is_a_service_error(tmp_path):
    with pytest.raises(ContractInferenceFailed):
        run_infer_schema(tmp_path / "no-landing", tmp_path / "contract.json", batch_id="b")
    assert not (tmp_path / "contract.json").exists()
