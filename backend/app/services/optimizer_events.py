"""Durable QAOA optimizer events with best-effort Redis live fan-out."""
from __future__ import annotations

import logging
import json
import math
import uuid
from datetime import datetime, timezone
from typing import Any

from redis import Redis
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal, bind_tenant
from app.models import OptimizerRunEvent

logger = logging.getLogger("aether.optimizer_events")
EVENT_TYPES = {"run_started", "evaluation_started", "evaluation", "run_completed", "run_failed"}
STATUSES = {"RUNNING", "SUCCEEDED", "FAILED"}


def validate_event(event: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize the public event envelope."""
    required = {"version", "run_id", "sequence", "evaluation", "expected_cut", "approximation_ratio", "shots", "gamma", "beta", "timestamp", "event_type", "status"}
    if set(event) != required:
        raise ValueError("event fields do not match the v1.0 contract")
    if event["version"] != "1.0" or not isinstance(event["run_id"], str):
        raise ValueError("invalid event version or run_id")
    try:
        uuid.UUID(event["run_id"])
    except (ValueError, TypeError) as exc:
        raise ValueError("run_id must be a UUID string") from exc
    if isinstance(event["sequence"], bool) or not isinstance(event["sequence"], int) or event["sequence"] < 1:
        raise ValueError("sequence must be an integer >= 1")
    if event["event_type"] not in EVENT_TYPES or event["status"] not in STATUSES:
        raise ValueError("invalid event_type or status")
    if event["evaluation"] is not None and (isinstance(event["evaluation"], bool) or not isinstance(event["evaluation"], int) or event["evaluation"] < 1):
        raise ValueError("evaluation must be a positive integer or null")
    if event["shots"] is not None and (isinstance(event["shots"], bool) or not isinstance(event["shots"], int) or event["shots"] < 1):
        raise ValueError("shots must be a positive integer or null")
    for field in ("expected_cut", "approximation_ratio"):
        value = event[field]
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
            raise ValueError(f"{field} must be finite or null")
    if event["expected_cut"] is not None and event["expected_cut"] < 0:
        raise ValueError("expected_cut must be nonnegative")
    if event["approximation_ratio"] is not None and not 0 <= event["approximation_ratio"] <= 1.0 + 1e-9:
        raise ValueError("approximation_ratio must be between 0 and 1")
    for field in ("gamma", "beta"):
        value = event[field]
        if value is not None and (not isinstance(value, list) or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in value)):
            raise ValueError(f"{field} must be a list of finite numbers or null")
    if event["gamma"] is not None and event["beta"] is not None and len(event["gamma"]) != len(event["beta"]):
        raise ValueError("gamma and beta must contain the same number of layers")
    if not isinstance(event["timestamp"], str):
        raise ValueError("timestamp must be timezone-aware ISO text")
    try:
        timestamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid timestamp") from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    expected_status = {"run_started": "RUNNING", "evaluation_started": "RUNNING", "evaluation": "RUNNING", "run_completed": "SUCCEEDED", "run_failed": "FAILED"}[event["event_type"]]
    if event["status"] != expected_status:
        raise ValueError("status does not match event_type")
    if event["event_type"] == "evaluation":
        if any(event[field] is None for field in ("evaluation", "expected_cut", "shots", "gamma", "beta")):
            raise ValueError("evaluation events require evaluation, expected_cut, shots, gamma, and beta")
    elif event["event_type"] == "evaluation_started":
        if event["evaluation"] is None or any(event[field] is not None for field in ("expected_cut", "approximation_ratio", "shots", "gamma", "beta")):
            raise ValueError("evaluation_started events require an evaluation number and no measurements")
    elif any(event[field] is not None for field in ("evaluation", "expected_cut", "approximation_ratio", "shots", "gamma", "beta")):
        raise ValueError("status events must not carry evaluation measurements")
    return event


def _event_key(attempt_id: uuid.UUID, event_type: str, evaluation: int | None) -> str:
    """Stable operation key within one worker attempt; a retry gets a new attempt id."""
    return f"{attempt_id}:{event_type}:{evaluation if evaluation is not None else '-'}"


class OptimizerEventPublisher:
    """Sequence events per job, commit first, then best-effort publish to Redis."""
    def __init__(self, job_id: uuid.UUID | str, experiment_id: uuid.UUID | str, tenant_id: uuid.UUID | str, *, attempt_id: uuid.UUID | str | None = None, session_factory=SessionLocal, redis_client=None):
        self.job_id, self.experiment_id, self.tenant_id = uuid.UUID(str(job_id)), uuid.UUID(str(experiment_id)), uuid.UUID(str(tenant_id))
        self.attempt_id = uuid.UUID(str(attempt_id)) if attempt_id is not None else uuid.uuid4()
        self.session_factory = session_factory
        self.redis_client = redis_client
        self._evaluation_offset: int | None = None

    def _read_evaluation_offset(self, session: Session) -> int:
        prior_events = session.execute(select(
            OptimizerRunEvent.event_key, OptimizerRunEvent.payload
        ).where(
            OptimizerRunEvent.job_id == self.job_id,
            OptimizerRunEvent.tenant_id == self.tenant_id,
        )).all()
        attempt_prefix = f"{self.attempt_id}:"
        return max(
            (
                payload.get("evaluation", 0) or 0
                for key, payload in prior_events
                if not key.startswith(attempt_prefix)
                and payload.get("event_type") in {"evaluation_started", "evaluation"}
            ),
            default=0,
        )

    def prior_evaluations(self) -> int:
        """Return the durable per-job evaluation reservations before this attempt."""
        if self._evaluation_offset is not None:
            return self._evaluation_offset
        session: Session = self.session_factory()
        try:
            bind_tenant(session, self.tenant_id)
            self._evaluation_offset = self._read_evaluation_offset(session)
            session.rollback()
            return self._evaluation_offset
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def best_prior_angles(self) -> tuple[list[float], list[float]] | None:
        """Choose the best completed prior measurement for a one-shot retry validation."""
        session: Session = self.session_factory()
        try:
            bind_tenant(session, self.tenant_id)
            rows = session.execute(select(OptimizerRunEvent.payload).where(
                OptimizerRunEvent.job_id == self.job_id,
                OptimizerRunEvent.tenant_id == self.tenant_id,
            )).scalars().all()
            eligible = [
                payload for payload in rows
                if payload.get("event_type") == "evaluation"
                and payload.get("expected_cut") is not None
                and payload.get("gamma") is not None
                and payload.get("beta") is not None
            ]
            if not eligible:
                return None
            chosen = max(eligible, key=lambda item: (item["expected_cut"], -item["sequence"]))
            return list(chosen["gamma"]), list(chosen["beta"])
        finally:
            session.rollback()
            session.close()

    def publish(self, event_type: str, *, evaluation=None, expected_cut=None, approximation_ratio=None, shots=None, gamma=None, beta=None, status="RUNNING") -> dict[str, Any]:
        if event_type not in EVENT_TYPES or status not in STATUSES:
            raise ValueError("invalid event_type or status")
        session: Session = self.session_factory()
        try:
            bind_tenant(session, self.tenant_id)
            # Serialize concurrent publishers for this run before reading MAX(sequence).
            session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": str(self.job_id)})
            event_key = _event_key(self.attempt_id, event_type, evaluation)
            if self._evaluation_offset is None:
                self._evaluation_offset = self._read_evaluation_offset(session)
            existing = session.execute(select(OptimizerRunEvent).where(
                OptimizerRunEvent.job_id == self.job_id,
                OptimizerRunEvent.tenant_id == self.tenant_id,
                OptimizerRunEvent.event_key == event_key,
            )).scalar_one_or_none()
            if existing is not None:
                payload = existing.payload
                session.rollback()
            else:
                latest = session.execute(select(func.max(OptimizerRunEvent.sequence)).where(OptimizerRunEvent.job_id == self.job_id, OptimizerRunEvent.tenant_id == self.tenant_id)).scalar_one()
                payload = validate_event({
                    "version": "1.0", "run_id": str(self.job_id), "sequence": (latest or 0) + 1,
                    "evaluation": evaluation + self._evaluation_offset if evaluation is not None else None,
                    "expected_cut": expected_cut, "approximation_ratio": approximation_ratio,
                    "shots": shots, "gamma": gamma, "beta": beta,
                    "timestamp": datetime.now(timezone.utc).isoformat(), "event_type": event_type, "status": status,
                })
                row = OptimizerRunEvent(job_id=self.job_id, experiment_id=self.experiment_id, tenant_id=self.tenant_id, sequence=payload["sequence"], event_key=event_key, payload=payload)
                session.add(row)
                session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
        logger.info(
            "optimizer event persisted job=%s type=%s sequence=%s evaluation=%s",
            self.job_id, event_type, payload["sequence"], payload["evaluation"],
        )
        owns_client = self.redis_client is None
        client = self.redis_client
        try:
            if client is None:
                client = Redis.from_url(settings.redis_url, decode_responses=True)
            client.publish(f"optimizer:job:{self.job_id}", json.dumps(payload, allow_nan=False))
        except Exception:
            logger.exception("optimizer event persisted but Redis publish failed (job=%s sequence=%s)", self.job_id, payload["sequence"])
        finally:
            if owns_client and client is not None:
                try:
                    client.close()
                except Exception:
                    logger.debug("failed to close temporary Redis client", exc_info=True)
        return payload
