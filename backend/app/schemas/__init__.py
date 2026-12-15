"""Pydantic request/response models."""

from __future__ import annotations

import math
import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.services.decision_engine import PLATFORM_MAX_QUBITS

# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=72)
    tenant_name: str | None = Field(default=None, max_length=200)

    @field_validator("password")
    @classmethod
    def password_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("password must not be blank")
        return v


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=72)


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class RefreshRequest(BaseModel):
    refresh_token: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    email: EmailStr
    role: str
    is_active: bool
    created_at: datetime


# --------------------------------------------------------------------------- #
# Experiments
# --------------------------------------------------------------------------- #

ConstraintModel = dict[str, Any]


class InstanceSpec(BaseModel):
    problem_class: Literal["maxcut"] = "maxcut"
    n_nodes: int = Field(ge=2, le=16)
    edges: list[tuple[int, int, float]]

    @field_validator("edges")
    @classmethod
    def edges_valid(cls, edges: list[tuple[int, int, float]], info) -> list[tuple[int, int, float]]:
        n = info.data.get("n_nodes")
        for u, v, w in edges:
            if u < 0 or v < 0:
                raise ValueError(f"edge ({u},{v}) references a negative node index")
            if u == v:
                raise ValueError(f"self-loop on node {u}")
            if n is not None and (u >= n or v >= n):
                raise ValueError(f"edge ({u},{v}) references a node outside 0..{n - 1}")
            if not math.isfinite(w):
                raise ValueError("edge weights must be finite")
            if w <= 0:
                raise ValueError("edge weights must be positive")
        return edges


class ExperimentSpec(BaseModel):
    """The user-facing experiment specification.

    Constraints are validated again by the decision engine; this layer only
    guarantees they are well formed before they are stored.
    """

    problem: InstanceSpec
    constraints: list[ConstraintModel] = Field(default_factory=list)
    candidate: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = Field(default=None, max_length=4000)

    @field_validator("candidate")
    @classmethod
    def candidate_types_valid(cls, candidate: dict[str, Any]) -> dict[str, Any]:
        for name in ("qubits", "depth", "shots", "seed"):
            if name in candidate and candidate[name] is not None:
                value = candidate[name]
                if not isinstance(value, int) or isinstance(value, bool):
                    raise ValueError(f"candidate.{name} must be an integer")
        for name in ("id", "backend", "framework"):
            if name in candidate and candidate[name] is not None:
                if not isinstance(candidate[name], str):
                    raise ValueError(f"candidate.{name} must be a string")
        optimizer = candidate.get("optimizer")
        if optimizer is not None:
            if not isinstance(optimizer, dict):
                raise ValueError("candidate.optimizer must be an object")
            unsupported = set(optimizer) - {"algorithm", "max_evaluations", "initial_step"}
            if unsupported:
                raise ValueError(
                    "candidate.optimizer has unsupported fields: "
                    + ", ".join(sorted(unsupported))
                )
            if optimizer.get("algorithm", "coordinate_pattern_search_v1") != "coordinate_pattern_search_v1":
                raise ValueError("candidate.optimizer.algorithm is unsupported")
            max_evaluations = optimizer.get("max_evaluations", 8)
            if (
                isinstance(max_evaluations, bool)
                or not isinstance(max_evaluations, int)
                or not 3 <= max_evaluations <= 12
            ):
                raise ValueError("candidate.optimizer.max_evaluations must be an integer from 3 to 12")
            initial_step = optimizer.get("initial_step", 0.25)
            if (
                isinstance(initial_step, bool)
                or not isinstance(initial_step, (int, float))
                or not math.isfinite(initial_step)
                or not 0.01 <= initial_step <= 1.0
            ):
                raise ValueError("candidate.optimizer.initial_step must be finite and between 0.01 and 1.0")
            if candidate.get("depth", 0) < 1:
                raise ValueError("candidate.optimizer requires candidate.depth >= 1")
            if candidate.get("shots", 1024) > 4096:
                raise ValueError("candidate.optimizer permits at most 4096 shots per evaluation")
        return candidate

    @model_validator(mode="after")
    def candidate_matches_problem(self) -> "ExperimentSpec":
        qubits = self.candidate.get("qubits")
        if qubits is None:
            return self
        n_nodes = self.problem.n_nodes
        # Over-ceiling candidates are still stored so the decision engine can
        # reject them structurally with E_QUBITS_EXCEEDED; every candidate
        # within the platform ceiling must match the graph exactly.
        if qubits <= PLATFORM_MAX_QUBITS and qubits != n_nodes:
            raise ValueError(
                f"candidate.qubits ({qubits}) must equal the graph size ({n_nodes})"
            )
        return self


class ExperimentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    specification: ExperimentSpec


class ExperimentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    name: str
    status: str
    specification: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class ExperimentList(BaseModel):
    items: list[ExperimentOut]
    total: int
    limit: int
    offset: int


class PilotRequest(BaseModel):
    """Explicit bounded simulator-only pilot; never a full experiment run."""
    seed: int = Field(ge=0, le=2**31 - 1)
    shots: int = Field(default=512, ge=32, le=1024)
    depth: int = Field(default=1, ge=1, le=4)
    backend: Literal["aer_simulator", "aer_simulator_noisy"] = "aer_simulator"


class PilotResponse(BaseModel):
    id: uuid.UUID
    experiment_id: uuid.UUID
    request_hash: str
    result: dict[str, Any]
    created_at: datetime


class SubmitResponse(BaseModel):
    experiment_id: uuid.UUID
    status: str
    job_id: uuid.UUID | None = None
    detail: str


class DecisionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    experiment_id: uuid.UUID
    outcome: str
    reason_codes: list[str]
    findings: list[dict[str, Any]]
    policy_version: str
    confidence: float | None
    detail: dict[str, Any]
    created_at: datetime


# --------------------------------------------------------------------------- #
# Evidence
# --------------------------------------------------------------------------- #


class EvidenceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    experiment_id: uuid.UUID
    sequence: int
    status: str
    evidence_version: str
    policy_version: str
    parent_hash: str
    content_hash: str | None
    manifest_hash: str | None
    manifest: dict[str, Any]
    created_at: datetime
    finalized_at: datetime | None


class EvidenceVerifyResult(BaseModel):
    verified: bool
    records_checked: int
    problems: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Settings / admin
# --------------------------------------------------------------------------- #


class PolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    value: dict[str, Any]
    is_hard: bool


class PolicyUpsert(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    value: dict[str, Any] = Field(default_factory=dict)
    is_hard: bool = True


class BackendInfo(BaseModel):
    name: str
    kind: Literal["simulator", "hardware"]
    available: bool
    max_qubits: int
    description: str


class HealthOut(BaseModel):
    status: str
    environment: str
    platform_version: str
    policy_version: str
    dependencies: dict[str, str] = Field(default_factory=dict)
