import pytest


@pytest.fixture(scope="session")
def spark():
    """One Spark session for the whole run, built by the runtime factory (ADR-0014)."""
    from dma.runtime.session import build_session

    session = build_session(app_name="dma-tests", master="local[2]", table_format="delta")
    yield session
    session.stop()
