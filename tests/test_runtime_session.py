import pytest


@pytest.mark.spark
def test_session_factory_applies_the_shared_settings(spark):
    conf = spark.conf

    assert spark.sparkContext.master == "local[2]"
    assert conf.get("spark.sql.session.timeZone") == "UTC"
    assert conf.get("spark.sql.caseSensitive") == "true"
    assert conf.get("spark.sql.ansi.enabled") == "true"
    assert spark.sparkContext.getConf().get("spark.ui.enabled") == "false"
    assert "DeltaSparkSessionExtension" in conf.get("spark.sql.extensions")


@pytest.mark.spark
def test_ansi_mode_raises_on_an_invalid_cast(spark):
    with pytest.raises(Exception, match="CAST_INVALID_INPUT"):
        spark.sql("SELECT CAST('abc' AS INT)").collect()
