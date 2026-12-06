"""Shared fixtures: fake-clock engine factory and a fast-config Flask app."""
from __future__ import annotations

import pytest

from app.config import EngineConfig
from app.domain.engine import JunctionEngine


def make_engine(
    junction_id: str = "A",
    audit: list | None = None,
    start_time: float = 1000.0,
    **cfg_over,
):
    """An engine with realistic timings, driven by explicit fake times.

    ``green_since`` is anchored at ``start_time`` (the tests' T0) so the
    minimum-green rule measures from the start of the scenario, not from
    the epoch.
    """
    config = EngineConfig(**cfg_over)
    sink = audit.append if audit is not None else None
    engine = JunctionEngine(junction_id, config=config, audit_sink=sink)
    engine.green_since = start_time
    return engine


@pytest.fixture
def engine():
    return make_engine()


@pytest.fixture
def fast_config() -> EngineConfig:
    """Shortened real-time durations for API tests (actor ticks in real time)."""
    return EngineConfig(
        yellow_seconds=0.3,
        all_red_seconds=0.2,
        min_green_seconds=0.3,
        max_green_seconds=5.0,
        starvation_threshold_seconds=30.0,
        manual_timeout_seconds=30.0,
        controller_timeout_seconds=0.6,
        controller_max_retries=3,
    )


@pytest.fixture
def app(tmp_path, fast_config):
    from app.api.flask_app import create_app

    application = create_app(
        config=fast_config, db_path=str(tmp_path / "test.db")
    )
    yield application
    application.extensions["junction_manager"].shutdown()


@pytest.fixture
def client(app):
    return app.test_client()
