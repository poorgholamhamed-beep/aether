#!/usr/bin/env python3
"""Verify the queued optimizer stream against a running Aether Compose stack.

Start the full stack first, then run from ``backend/``:

    python scripts/compose_queue_stream_smoke.py

This deliberately uses the public API and its scoped WebSocket ticket; it does not
connect to the database as an owner or bypass the app role's RLS policies.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

API_ROOT = os.environ.get("AETHER_API_ROOT", "http://127.0.0.1:8000").rstrip("/")
WS_TIMEOUT = float(os.environ.get("AETHER_WS_TIMEOUT", "90"))


def request(method: str, path: str, *, token: str | None = None, data: dict | None = None) -> Any:
    body = json.dumps(data).encode("utf-8") if data is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{API_ROOT}{path}", data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} returned HTTP {exc.code}: {detail}") from exc
    return json.loads(raw) if raw else None


def issue_ticket(experiment_id: str, job_id: str, token: str) -> str:
    result = request(
        "POST",
        f"/api/v1/experiments/{experiment_id}/jobs/{job_id}/stream-ticket",
        token=token,
        data={},
    )
    ticket = result.get("ticket")
    if not ticket:
        raise RuntimeError("stream-ticket endpoint returned no scoped ticket")
    return ticket


def ws_url(job_id: str) -> str:
    parsed = urllib.parse.urlsplit(API_ROOT)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urllib.parse.urlunsplit((scheme, parsed.netloc, f"/api/v1/ws/jobs/{job_id}", "", ""))


def receive_event(socket, timeout: float) -> dict[str, Any]:
    raw = socket.recv(timeout=timeout)
    event = json.loads(raw)
    if not isinstance(event, dict) or not isinstance(event.get("sequence"), int):
        raise RuntimeError(f"invalid WebSocket event payload: {raw!r}")
    return event


def main() -> None:
    suffix = uuid.uuid4().hex[:12]
    email = f"compose-stream-{suffix}@example.com"
    password = f"Aether-{uuid.uuid4().hex}-test"
    account = request(
        "POST",
        "/api/v1/auth/register",
        data={"email": email, "password": password, "tenant_name": f"compose-{suffix}"},
    )
    token = account["access_token"]
    headers_token = token

    specification = {
        "problem": {
            "problem_class": "maxcut",
            "n_nodes": 5,
            "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 3, 1.0], [3, 4, 1.0], [4, 0, 1.0]],
        },
        "candidate": {
            "qubits": 5,
            "depth": 2,
            "shots": 1024,
            "backend": "aer_simulator",
            "seed": 19,
            "optimizer": {
                "algorithm": "coordinate_pattern_search_v1",
                "max_evaluations": 6,
                "initial_step": 0.25,
            },
            "cost_estimate": {"value": 0.0, "provenance": "estimated"},
            "runtime_estimate": {"value": 0.5, "provenance": "estimated"},
            "quality_estimate": {
                "value": 1.02,
                "provenance": "estimated",
                "ci95": [1.01, 1.03],
            },
        },
    }
    experiment = request(
        "POST",
        "/api/v1/experiments",
        token=headers_token,
        data={"name": f"compose-stream-{suffix}", "specification": specification},
    )
    experiment_id = experiment["id"]
    submitted = request(
        "POST", f"/api/v1/experiments/{experiment_id}/submit", token=headers_token, data={}
    )
    job_id = submitted.get("job_id")
    if not job_id:
        raise RuntimeError(
            "decision did not create an approved quantum job: "
            f"status={submitted.get('status')!r}, detail={submitted.get('detail')!r}"
        )

    # Connect quickly after submit. If the worker already emitted events they are
    # replayed from PostgreSQL; subsequent events arrive via the subscribed channel.
    ticket = issue_ticket(experiment_id, job_id, headers_token)
    first_batch: list[dict[str, Any]] = []
    with connect(ws_url(job_id), open_timeout=15, close_timeout=3, max_size=1_000_000) as socket:
        socket.send(json.dumps({"type": "auth", "ticket": ticket, "last_sequence": 0}))
        for _ in range(2):
            first_batch.append(receive_event(socket, WS_TIMEOUT))
    if not first_batch:
        raise RuntimeError("authenticated WebSocket delivered no initial optimizer events")
    first_sequences = [event["sequence"] for event in first_batch]
    if first_sequences != list(range(1, first_sequences[-1] + 1)):
        raise RuntimeError(f"initial WebSocket event sequence has a gap: {first_sequences}")
    cursor = first_sequences[-1]

    # A fresh ticket and cursor simulate a browser reconnect after a dropped socket.
    ticket = issue_ticket(experiment_id, job_id, headers_token)
    replay_tail: list[dict[str, Any]] = []
    with connect(ws_url(job_id), open_timeout=15, close_timeout=3, max_size=1_000_000) as socket:
        socket.send(json.dumps({"type": "auth", "ticket": ticket, "last_sequence": cursor}))
        deadline = time.monotonic() + WS_TIMEOUT
        while time.monotonic() < deadline:
            try:
                event = receive_event(socket, max(1.0, deadline - time.monotonic()))
            except ConnectionClosed:
                break
            if event["sequence"] != cursor + 1:
                raise RuntimeError(
                    f"reconnect sequence gap/duplicate: expected {cursor + 1}, "
                    f"received {event['sequence']}"
                )
            replay_tail.append(event)
            cursor = event["sequence"]
            if event["event_type"] in {"run_completed", "run_failed"}:
                break
    if not replay_tail or replay_tail[-1]["event_type"] != "run_completed":
        raise RuntimeError("reconnected stream did not receive a successful terminal event")

    history = request(
        "GET",
        f"/api/v1/experiments/{experiment_id}/jobs/{job_id}/events?after_sequence=0&limit=500",
        token=headers_token,
    )
    events = history["events"]
    sequences = [event["sequence"] for event in events]
    if sequences != list(range(1, len(sequences) + 1)):
        raise RuntimeError(f"durable PostgreSQL event sequence is not contiguous: {sequences}")
    if [event["sequence"] for event in replay_tail] != [n for n in sequences if n > first_sequences[-1]]:
        raise RuntimeError("WebSocket reconnect replay does not match durable event history")
    if not events or events[-1]["event_type"] != "run_completed":
        raise RuntimeError("durable history has no successful terminal event")

    jobs = request("GET", f"/api/v1/experiments/{experiment_id}/jobs", token=headers_token)
    quantum_job = next((row for row in jobs if row["id"] == job_id), None)
    if not quantum_job or quantum_job["status"] != "SUCCEEDED":
        raise RuntimeError(f"worker did not finalize the queued job successfully: {quantum_job}")

    print(json.dumps({
        "result": "PASS",
        "experiment_id": experiment_id,
        "job_id": job_id,
        "job_status": quantum_job["status"],
        "event_count": len(events),
        "first_websocket_sequences": first_sequences,
        "replayed_sequences": [event["sequence"] for event in replay_tail],
        "terminal_event": events[-1]["event_type"],
    }, indent=2))


if __name__ == "__main__":
    main()
