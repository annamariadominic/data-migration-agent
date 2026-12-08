"""The record reader (vendored runtime): positions, ids and parse errors (ADR-0005, contract B)."""

import hashlib
from pathlib import Path

import pytest

from dma.runtime.reader import LANDING_COLUMNS, SourceFile, read_jsonl

FIXTURES = Path(__file__).resolve().parents[1] / "examples" / "fixtures"


def _source(tmp_path: Path, name: str, text: str) -> SourceFile:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return SourceFile(
        path=path, relative=name, sha256=hashlib.sha256(path.read_bytes()).hexdigest()
    )


@pytest.mark.unit
def test_positions_and_ordinals_follow_the_files_in_order(tmp_path):
    a = _source(tmp_path, "a.jsonl", '{"x": 1}\n{"x": 2}\n')
    b = _source(tmp_path, "b.jsonl", '{"x": 3}\n')

    rows = list(read_jsonl([a, b], source_id="mig-1"))

    assert [r["_source_file"] for r in rows] == ["a.jsonl", "a.jsonl", "b.jsonl"]
    assert [r["_source_position"] for r in rows] == ["L000001", "L000002", "L000001"]
    assert [r["_src_ordinal"] for r in rows] == [0, 1, 2]
    assert [r["_raw"] for r in rows] == ['{"x": 1}', '{"x": 2}', '{"x": 3}']
    assert all(set(r) == set(LANDING_COLUMNS) for r in rows)


@pytest.mark.unit
def test_two_identical_records_share_record_hash_but_not_ingest_id(tmp_path):
    src = _source(tmp_path, "dup.jsonl", '{"id": "a", "v": 1}\n{"id": "a", "v": 1}\n')

    first, second = read_jsonl([src], source_id="mig-1")

    assert first["_record_hash"] == second["_record_hash"]
    assert first["_ingest_id"] != second["_ingest_id"]


@pytest.mark.unit
def test_record_hash_ignores_key_order_and_whitespace(tmp_path):
    src = _source(tmp_path, "k.jsonl", '{"a": 1, "b": [1, 2]}\n{"b":[1,2],"a":1}\n')

    first, second = read_jsonl([src], source_id="mig-1")

    assert first["_record_hash"] == second["_record_hash"]
    assert first["_raw"] != second["_raw"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("line", "error_start"),
    [
        ('{"id": "a", "v":', "invalid JSON"),
        ("[1, 2, 3]", "not a JSON object"),
        ('"just a string"', "not a JSON object"),
        ("null", "not a JSON object"),
    ],
)
def test_unparseable_lines_keep_their_raw_text_and_get_a_parse_error(tmp_path, line, error_start):
    src = _source(tmp_path, "bad.jsonl", line + "\n")

    (row,) = read_jsonl([src], source_id="mig-1")

    assert row["_raw"] == line
    assert row["_record_hash"] is None
    assert row["_parse_error"].startswith(error_start)


@pytest.mark.unit
def test_blank_lines_are_skipped_but_still_numbered_and_crlf_is_stripped(tmp_path):
    src = _source(tmp_path, "crlf.jsonl", '{"x": 1}\r\n\r\n   \n{"x": 2}\r\n')

    rows = list(read_jsonl([src], source_id="mig-1"))

    assert [r["_source_position"] for r in rows] == ["L000001", "L000004"]
    assert [r["_raw"] for r in rows] == ['{"x": 1}', '{"x": 2}']
    assert [r["_src_ordinal"] for r in rows] == [0, 1]


@pytest.mark.unit
def test_ingest_id_changes_with_source_id_and_file_content(tmp_path):
    src = _source(tmp_path, "a.jsonl", '{"x": 1}\n')
    other = _source(tmp_path / "b", "a.jsonl", '{"x": 1}\n\n')  # same record, other bytes
    edited = SourceFile(path=other.path, relative=src.relative, sha256=other.sha256)

    (base,) = read_jsonl([src], source_id="mig-1")
    (other_source,) = read_jsonl([src], source_id="mig-2")
    (other_file,) = read_jsonl([edited], source_id="mig-1")

    assert len({base["_ingest_id"], other_source["_ingest_id"], other_file["_ingest_id"]}) == 3


@pytest.mark.unit
def test_the_yelp_like_fixture_reads_as_its_sidecar_says():
    import yaml

    path = FIXTURES / "yelp_like_50.jsonl"
    sidecar = yaml.safe_load((FIXTURES / "yelp_like_50.cases.yaml").read_text())
    src = SourceFile(
        path=path, relative=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest()
    )
    cases = {c["case"]: c for c in sidecar["cases"]}

    rows = list(read_jsonl([src], source_id="mig-1"))

    assert len(rows) == sidecar["records"]
    errors = [r for r in rows if r["_parse_error"]]
    assert len(errors) == 1 and cases["malformed_json"]["raw_contains"] in errors[0]["_raw"]
    dup = [r for r in rows if cases["exact_duplicate_line"]["raw_contains"] in r["_raw"]]
    assert len(dup) == 2 and dup[0]["_record_hash"] == dup[1]["_record_hash"]
    assert len({r["_ingest_id"] for r in rows}) == len(rows)


@pytest.mark.unit
def test_a_lone_surrogate_escape_parses_and_gets_a_record_hash(tmp_path):
    source = _source(tmp_path, "a.jsonl", '{"a": "\\ud800"}\n')
    (row,) = read_jsonl([source], source_id="mig-1")
    assert row["_parse_error"] is None and row["_record_hash"]
    assert row["_raw"] == '{"a": "\\ud800"}'


@pytest.mark.unit
def test_record_hash_of_non_ascii_text_is_unchanged_by_the_surrogate_fix():
    from dma.runtime.reader import record_hash

    expected = hashlib.sha256('{"a":"café"}'.encode()).hexdigest()
    assert record_hash({"a": "café"}) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("line", "error_start"),
    [
        ('{"x": 1, "x": 2}', "duplicate key 'x'"),
        ('{"a": {"y": 1, "y": 1}}', "duplicate key 'y'"),
        ('{"items": [{"k": 1, "k": 2}]}', "duplicate key 'k'"),
        ('{"v": NaN}', "non-finite number NaN"),
        ('{"v": -Infinity}', "non-finite number -Infinity"),
        ('{"v": 1e400}', "non-finite number 1e400"),
    ],
    ids=["root-dup", "nested-dup", "dup-in-array", "nan", "neg-infinity", "overflow"],
)
def test_ambiguous_keys_and_non_finite_numbers_are_parse_errors(tmp_path, line, error_start):
    """json.loads would keep the last duplicate and turn these numbers into inf or nan, while
    Spark reads the raw text: the two would disagree, so the record is not parseable."""
    (row,) = read_jsonl([_source(tmp_path, "bad.jsonl", line + "\n")], source_id="m")
    assert row["_parse_error"].startswith(error_start)
    assert row["_raw"] == line and row["_record_hash"] is None


@pytest.mark.unit
def test_keys_differing_only_in_case_and_finite_numbers_stay_parseable(tmp_path):
    line = '{"Status": "A", "status": "a", "big": 1e300, "int": 123456789012345678901234567890}'
    (row,) = read_jsonl([_source(tmp_path, "ok.jsonl", line + "\n")], source_id="m")
    assert row["_parse_error"] is None and row["_record_hash"] is not None


@pytest.mark.unit
def test_verified_refuses_a_file_whose_content_changed(tmp_path):
    from dma.runtime.reader import verified

    src = _source(tmp_path, "a.jsonl", '{"x": 1}\n')
    assert verified([src]) == [src]
    src.path.write_text('{"x": 2}\n')  # same size, different content
    with pytest.raises(ValueError, match="a.jsonl"):
        verified([src])


@pytest.mark.unit
def test_the_reader_refuses_bytes_that_do_not_match_the_manifest_hash(tmp_path):
    """The hash is taken over the bytes read, so a file changed after `verified` still fails."""
    from dma.runtime.reader import read_jsonl

    src = _source(tmp_path, "a.jsonl", '{"x": 1}\n')
    src.path.write_text('{"x": 2}\n')
    with pytest.raises(ValueError, match="does not match its manifest hash"):
        list(read_jsonl([src], source_id="s"))
