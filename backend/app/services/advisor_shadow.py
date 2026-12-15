"""Offline advisor shadow boundary.

This module is intentionally not wired to an API, worker, ORM, or event bus.
It accepts an explicit feature snapshot and returns a separately-provenanced
observation. The environment switch is an operator kill switch; disabled is the
safe default. It cannot write experiments, decisions, evidence, budgets, or jobs.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

from app.services.advisor import HistoricalAverageAdvisor


SHADOW_PROVENANCE = "advisor_shadow_observation_v1"


@dataclass(frozen=True)
class ShadowObservation:
    provenance: str
    suggestion: Mapping[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"provenance": self.provenance, "suggestion": dict(self.suggestion)}


def shadow_enabled() -> bool:
    """Read kill switch at call time so an operator can disable immediately."""
    return os.getenv("AETHER_ADVISOR_SHADOW_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def evaluate_shadow(
    advisor: HistoricalAverageAdvisor,
    state_features: Mapping[str, Any],
    seed: int,
) -> ShadowObservation | None:
    """Return an in-memory observation only when the operator enables shadow."""
    if not shadow_enabled():
        return None
    suggestion = advisor.suggest(state_features, seed).as_dict()
    return ShadowObservation(provenance=SHADOW_PROVENANCE, suggestion=suggestion)


__all__ = ["SHADOW_PROVENANCE", "ShadowObservation", "evaluate_shadow", "shadow_enabled"]
