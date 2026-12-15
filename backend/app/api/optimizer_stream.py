"""Authenticated ticket issuance, durable event history and live job stream."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import Principal, require_researcher
from app.core.config import settings
from app.core.database import bind_tenant, get_session
from app.models import Experiment, Job, JobType, OptimizerRunEvent
from app.services.optimizer_events import validate_event

router = APIRouter(tags=["optimizer-stream"])
TICKET_TYPE = "optimizer_stream"


class TicketOut(BaseModel):
    ticket: str
    expires_in: int = 60


class EventPage(BaseModel):
    events: list[dict[str, Any]]
    next_after_sequence: int | None
    next_before_sequence: int | None = None


def _owned_job(session: Session, experiment_id: uuid.UUID, job_id: uuid.UUID, principal: Principal) -> Job:
    bind_tenant(session, principal.tenant_id)
    exp = session.execute(select(Experiment.id).where(Experiment.id == experiment_id, Experiment.tenant_id == principal.tenant_id)).scalar_one_or_none()
    job = session.execute(select(Job).where(Job.id == job_id, Job.experiment_id == experiment_id, Job.tenant_id == principal.tenant_id, Job.type == JobType.QUANTUM)).scalar_one_or_none()
    if exp is None or job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@router.post("/experiments/{experiment_id}/jobs/{job_id}/stream-ticket", response_model=TicketOut)
def issue_stream_ticket(experiment_id: uuid.UUID, job_id: uuid.UUID, principal: Principal = Depends(require_researcher), session: Session = Depends(get_session)):
    _owned_job(session, experiment_id, job_id, principal)
    now = datetime.now(timezone.utc)
    ticket = jwt.encode({"type": TICKET_TYPE, "sub": str(principal.user_id), "tenant_id": str(principal.tenant_id), "experiment_id": str(experiment_id), "job_id": str(job_id), "iat": now, "exp": now + timedelta(seconds=60)}, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return {"ticket": ticket, "expires_in": 60}


@router.get("/experiments/{experiment_id}/jobs/{job_id}/events", response_model=EventPage)
def event_history(experiment_id: uuid.UUID, job_id: uuid.UUID, after_sequence: int = Query(default=0, ge=0), before_sequence: int | None = Query(default=None, ge=1), limit: int = Query(default=100, ge=1, le=500), principal: Principal = Depends(require_researcher), session: Session = Depends(get_session)):
    _owned_job(session, experiment_id, job_id, principal)
    q = select(OptimizerRunEvent).where(OptimizerRunEvent.job_id == job_id, OptimizerRunEvent.experiment_id == experiment_id, OptimizerRunEvent.tenant_id == principal.tenant_id, OptimizerRunEvent.sequence > after_sequence)
    if before_sequence is not None:
        q = q.where(OptimizerRunEvent.sequence < before_sequence)
    ordering = OptimizerRunEvent.sequence.desc() if before_sequence is not None else OptimizerRunEvent.sequence.asc()
    rows = session.execute(q.order_by(ordering).limit(limit + 1)).scalars().all()
    more = len(rows) > limit
    rows = rows[:limit]
    if before_sequence is not None:
        rows.reverse()
        return {
            "events": [r.payload for r in rows],
            "next_after_sequence": None,
            "next_before_sequence": rows[0].sequence if more and rows else None,
        }
    return {
        "events": [r.payload for r in rows],
        "next_after_sequence": rows[-1].sequence if more and rows else None,
        "next_before_sequence": None,
    }


def _check_ws_ticket(token: str, job_id: uuid.UUID) -> dict:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        if payload.get("type") != TICKET_TYPE or payload.get("job_id") != str(job_id):
            raise ValueError("ticket scope mismatch")
        uuid.UUID(payload["sub"]); uuid.UUID(payload["tenant_id"]); uuid.UUID(payload["experiment_id"])
        return payload
    except (jwt.InvalidTokenError, KeyError, ValueError, TypeError) as exc:
        raise ValueError("invalid or expired stream ticket") from exc


def _read_events(tenant_id: str, job_id: uuid.UUID, experiment_id: uuid.UUID, after: int, limit: int = 500) -> list[dict[str, Any]]:
    from app.core.database import SessionLocal
    session = SessionLocal()
    try:
        bind_tenant(session, tenant_id)
        rows = session.execute(select(OptimizerRunEvent).where(OptimizerRunEvent.tenant_id == uuid.UUID(tenant_id), OptimizerRunEvent.job_id == job_id, OptimizerRunEvent.experiment_id == experiment_id, OptimizerRunEvent.sequence > after).order_by(OptimizerRunEvent.sequence).limit(limit)).scalars().all()
        return [row.payload for row in rows]
    finally:
        session.close()


@router.websocket("/ws/jobs/{job_id}")
async def job_stream(websocket: WebSocket, job_id: uuid.UUID):
    await websocket.accept()
    try:
        auth = await asyncio.wait_for(websocket.receive_json(), timeout=8)
        if not isinstance(auth, dict) or auth.get("type") != "auth" or not isinstance(auth.get("last_sequence"), int) or isinstance(auth.get("last_sequence"), bool) or auth["last_sequence"] < 0:
            raise ValueError("invalid auth message")
        claims = _check_ws_ticket(auth.get("ticket", ""), job_id)
        # Verify ticket identity remains an active researcher and that job ownership still matches.
        from app.core.database import SessionLocal
        session = SessionLocal()
        try:
            bind_tenant(session, claims["tenant_id"])
            from app.models import User
            user = session.execute(select(User).where(User.id == uuid.UUID(claims["sub"]), User.tenant_id == uuid.UUID(claims["tenant_id"]), User.is_active.is_(True), User.role.in_(["researcher", "admin", "owner"]))).scalar_one_or_none()
            job = session.execute(select(Job).where(Job.id == job_id, Job.tenant_id == uuid.UUID(claims["tenant_id"]), Job.experiment_id == uuid.UUID(claims["experiment_id"]), Job.type == JobType.QUANTUM)).scalar_one_or_none()
            if not user or not job:
                raise ValueError("ticket scope no longer authorized")
        finally:
            session.close()
        # Subscribe first, then read durable history: no publish/replay gap.
        redis = AsyncRedis.from_url(settings.redis_url, decode_responses=True)
        pubsub = redis.pubsub()
        channel = f"optimizer:job:{job_id}"
        await pubsub.subscribe(channel)
        cursor = auth["last_sequence"]
        # Page replay until caught up; a single bounded query must not strand
        # a reconnecting client when a run has more than 500 persisted events.
        while True:
            rows = await asyncio.to_thread(_read_events, claims["tenant_id"], job_id, uuid.UUID(claims["experiment_id"]), cursor)
            if not rows:
                break
            for event in rows:
                if event["sequence"] > cursor:
                    await websocket.send_json(event)
                    cursor = event["sequence"]
                if event["event_type"] in {"run_completed", "run_failed"}:
                    await websocket.close(code=1000, reason="run finished")
                    return
            if len(rows) < 500:
                break
        while True:
            message_task = asyncio.create_task(pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0))
            receive_task = asyncio.create_task(websocket.receive_text())
            done, pending = await asyncio.wait(
                {message_task, receive_task},
                timeout=1.1,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if receive_task in done:
                client_message = receive_task.result()
                try:
                    if json.loads(client_message).get("type") == "ping":
                        await websocket.send_json({"type": "pong"})
                except (json.JSONDecodeError, AttributeError):
                    pass
            message = message_task.result() if message_task in done else None
            if message and message.get("data"):
                try:
                    incoming = validate_event(json.loads(message["data"]))
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                if incoming["sequence"] <= cursor:
                    continue
                if incoming["sequence"] > cursor + 1:
                    while cursor + 1 < incoming["sequence"]:
                        gaps = await asyncio.to_thread(_read_events, claims["tenant_id"], job_id, uuid.UUID(claims["experiment_id"]), cursor)
                        if not gaps:
                            break
                        for item in gaps:
                            if cursor < item["sequence"] < incoming["sequence"]:
                                await websocket.send_json(item)
                                cursor = item["sequence"]
                        if len(gaps) < 500:
                            break
                if incoming["sequence"] > cursor:
                    await websocket.send_json(incoming); cursor = incoming["sequence"]
                if incoming["event_type"] in {"run_completed", "run_failed"}:
                    await websocket.close(code=1000, reason="run finished")
                    break
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception as exc:
        try: await websocket.close(code=4401 if isinstance(exc, (ValueError, asyncio.TimeoutError)) else 1011, reason=str(exc)[:120])
        except Exception: pass
    finally:
        try:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()
            await redis.aclose()
        except Exception:
            pass
