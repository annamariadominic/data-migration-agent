import pytest

from dma.runtime.io import read_table, write_table


@pytest.mark.spark
@pytest.mark.parametrize(
    ("table_format", "marker"), [("delta", "_delta_log"), ("parquet", "_SUCCESS")]
)
def test_a_table_round_trips_in_either_format(spark, tmp_path, table_format, marker):
    path = tmp_path / "business"
    df = spark.createDataFrame([("b1", 4.5), ("b2", None)], "business_id string, stars double")

    write_table(df, path, table_format)
    back = read_table(spark, path, table_format)

    assert (path / marker).exists()
    assert sorted(back.collect()) == sorted(df.collect())


@pytest.mark.spark
def test_writing_twice_replaces_the_table(spark, tmp_path):
    path = tmp_path / "t"
    write_table(spark.createDataFrame([(1,)], "x int"), path, "delta")
    write_table(spark.createDataFrame([(2,), (3,)], "x int"), path, "delta")

    assert sorted(r.x for r in read_table(spark, path, "delta").collect()) == [2, 3]
