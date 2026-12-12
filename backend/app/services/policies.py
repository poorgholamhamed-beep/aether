"""Platform-default hard constraints.

These are appended to every evaluation and cannot be removed by a user: they are
the platform's own safety limits, not a preference. A user constraint may tighten
one of these but never loosen it.

The numeric ceilings come from the decision engine (which owns them) so there is
exactly one definition of "too expensive" or "too deep" in the codebase.
"""

from __future__ import annotations

from app.services.decision_engine import (
    PLATFORM_MAX_COST_USD,
    PLATFORM_MAX_RUNTIME_SECONDS,
    Constraint,
    Operator,
    Severity,
)

PLATFORM_DEFAULT_CONSTRAINTS: tuple[Constraint, ...] = (
    Constraint(
        code="MAX_ESTIMATED_COST_USD",
        kind="budget",
        severity=Severity.HARD,
        limit=PLATFORM_MAX_COST_USD,
        operator=Operator.LE,
    ),
    Constraint(
        code="MAX_RUNTIME_SECONDS",
        kind="budget",
        severity=Severity.HARD,
        limit=PLATFORM_MAX_RUNTIME_SECONDS,
        operator=Operator.LE,
    ),
    Constraint(
        code="MIN_QUALITY_VS_BASELINE",
        kind="quality",
        severity=Severity.HARD,
        limit=0.98,
        operator=Operator.GE,
    ),
)

__all__ = ["PLATFORM_DEFAULT_CONSTRAINTS"]
