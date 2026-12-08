"""Service.get_profile: the batch's profile on its design sample, cached by profile_id (T11)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dma.service import BatchNotFound, ContractNotFound, Profile, Upload

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "fixtures" / "generic_nested_20.jsonl"


def _contract(fields):
    return {
        "spark_schema": {"type": "struct", "fields": []},
        "fields": [{"path": p, "type": t, "all_null": n} for p, t, n in fields],
        "schema_fingerprint": "f" * 16,
        "parseable_records": 0,
        "parse_error_records": 0,
    }


@pytest.fixture
def registered(service, monkeypatch):
    """Registers a batch whose contract.json holds the given fields (the unit-tier stub)."""

    def register(data: bytes, fields):
        def infer(landing, out, batch_id):
            out.write_text(json.dumps({"batch_id": batch_id, **_contract(fields)}))

        monkeypatch.setattr("dma.service.batches.run_infer_schema", infer)
        m = service.create_migration("profiled")
        batch = service.register_uploads(m.migration_id, [Upload(name="a.jsonl", data=data)])
        return m.migration_id, batch.batch_id

    return register


@pytest.mark.unit
def test_the_profile_covers_the_contract_paths_on_parseable_records(service, registered):
    data = b'{"id": "a", "n": 1}\nbad\n{"id": "b", "n": null}\n{"id": "c"}\n'
    mid, bid = registered(data, [("id", "string", False), ("n", "bigint", False)])

    profile = service.get_profile(mid, bid)

    assert isinstance(profile, Profile)
    assert profile.batch_id == bid and profile.record_count == 3  # the bad line is left out
    assert profile.schema_fingerprint == "f" * 16
    assert (profile.sample_size, profile.seed, profile.top_k) == (2000, 42, 5)
    n = {p.path: p for p in profile.paths}["n"]
    assert (n.count, n.null_count) == (3, 2)
    assert [(k.row_source, k.path) for k in profile.candidate_keys] == [("root", "id")]


@pytest.mark.unit
def test_the_profile_is_cached_under_its_profile_id(service, registered):
    mid, bid = registered(b'{"id": "a"}\n{"id": "b"}\n', [("id", "string", False)])
    first = service.get_profile(mid, bid)
    cached = service.workspace.migration_dir(mid) / "profiles" / f"{first.profile_id}.json"
    assert cached.is_file()

    stored = json.loads(cached.read_text())
    stored["record_count"] = 99  # a later call reads the file, not the landing
    cached.write_text(json.dumps(stored))
    assert service.get_profile(mid, bid).record_count == 99


@pytest.mark.unit
def test_another_sampling_config_gets_another_profile(service, registered, config_path):
    from dma.service import open_service

    mid, bid = registered(FIXTURE.read_bytes(), [("id", "string", False)])
    default = service.get_profile(mid, bid)

    text = config_path.read_text().replace("design_sample_size: 2000", "design_sample_size: 5")
    config_path.write_text(text)
    small = open_service(config_path).get_profile(mid, bid)

    assert small.profile_id != default.profile_id
    assert (default.record_count, small.record_count) == (20, 5)
    assert small.sample_size == 5


@pytest.mark.unit
def test_the_summary_is_available_from_the_service(service, registered):
    mid, bid = registered(b'{"id": "a"}\n{"id": "b"}\n', [("id", "string", False)])
    assert service.profile_summary(mid, bid) == service.get_profile(mid, bid).summary()
    assert service.profile_summary(mid, bid).startswith("id: string | nulls 0% | distinct 2")


@pytest.mark.unit
def test_an_unknown_batch_or_missing_contract_is_a_service_error(service, registered):
    mid, bid = registered(b'{"id": "a"}\n', [("id", "string", False)])
    with pytest.raises(BatchNotFound):
        service.get_profile(mid, "0" * 16)
    (service.workspace.batch_dir(mid, bid) / "contract.json").unlink()
    with pytest.raises(ContractNotFound):
        service.get_profile(mid, bid)


@pytest.mark.spark
def test_the_generic_fixture_is_profiled_on_its_inferred_contract(service):
    m = service.create_migration("generic")
    batch = service.register_files(m.migration_id, [FIXTURE])
    contract = service.get_contract(m.migration_id, batch.batch_id)

    profile = service.get_profile(m.migration_id, batch.batch_id)

    assert [p.path for p in profile.paths] == [f.path for f in contract.fields]
    paths = {p.path: p for p in profile.paths}
    assert paths["notes"].all_null and paths["notes"].null_rate == 1.0
    assert paths["items[].tags[]"].type == "string"
    assert paths["items"].element_paths == (
        "items[].qty",
        "items[].sku",
        "items[].tags",
        "items[].unit_price",
    )
    assert ("root", "id") in {(k.row_source, k.path) for k in profile.candidate_keys}
    assert len(profile.summary().splitlines()) == len(contract.fields)
