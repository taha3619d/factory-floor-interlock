"""Application / engine configuration.

All timing values live here so tests can inject shortened durations
(config injection) and the HTTP layer never hard-codes a timing constant.
Environment overrides are supported for the demo/smoke-test scenario.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class EngineConfig:
    # --- Signal timing -------------------------------------------------
    yellow_seconds: float = 5.0        # GREEN -> YELLOW duration
    all_red_seconds: float = 2.0       # mandatory all-red clearance
    min_green_seconds: float = 8.0     # an axis keeps green at least this long
    max_green_seconds: float = 60.0    # force rotation after this, if demand waits

    # --- Scheduler -----------------------------------------------------
    starvation_threshold_seconds: float = 45.0  # wait beyond this -> big boost
    score_queue_weight: float = 10.0
    score_priority_weight: float = 2.0
    score_wait_weight: float = 0.5
    starvation_boost: float = 1000.0
    switch_margin: float = 5.0         # challenger must beat holder by this

    # --- Manual override ----------------------------------------------
    manual_timeout_seconds: float = 120.0

    # --- Controller link ----------------------------------------------
    controller_timeout_seconds: float = 3.0
    controller_max_retries: int = 3

    @classmethod
    def from_env(cls) -> "EngineConfig":
        def f(name: str, default: float) -> float:
            raw = os.environ.get(name)
            return float(raw) if raw not in (None, "") else default

        base = cls()
        return cls(
            yellow_seconds=f("FACTORY_YELLOW_SECONDS", base.yellow_seconds),
            all_red_seconds=f("FACTORY_ALL_RED_SECONDS", base.all_red_seconds),
            min_green_seconds=f("FACTORY_MIN_GREEN_SECONDS", base.min_green_seconds),
            max_green_seconds=f("FACTORY_MAX_GREEN_SECONDS", base.max_green_seconds),
            starvation_threshold_seconds=f(
                "FACTORY_STARVATION_SECONDS", base.starvation_threshold_seconds
            ),
            manual_timeout_seconds=f(
                "FACTORY_MANUAL_TIMEOUT_SECONDS", base.manual_timeout_seconds
            ),
            controller_timeout_seconds=f(
                "FACTORY_CONTROLLER_TIMEOUT_SECONDS", base.controller_timeout_seconds
            ),
        )
