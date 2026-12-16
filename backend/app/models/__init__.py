"""SQLAlchemy models.

Every tenant-scoped table carries ``tenant_id`` and is covered by a Row Level
Security policy created in the migration. ``EvidenceRecord`` rows are immutable
once finalized, enforced by a database trigger as well as by the application.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# --------------------------------------------------------------------------- #
# Tenancy and identity
# --------------------------------------------------------------------------- #


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    llm_provider_consent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    users: Mapped[list["User"]] = relationship(back_populates="tenant")


class UserRole:
    OWNER = "owner"
    ADMIN = "admin"
    RESEARCHER = "researcher"
    VIEWER = "viewer"
    ALL = (OWNER, ADMIN, RESEARCHER, VIEWER)


class User(Base, TimestampMixin):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_users_tenant_email"),
        UniqueConstraint("tenant_id", "id", name="uq_users_tenant_id"),
        CheckConstraint(
            "role in ('owner','admin','researcher','viewer')", name="ck_users_role"
        ),
        Index("ix_users_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default=UserRole.RESEARCHER)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    tenant: Mapped[Tenant] = relationship(back_populates="users")


# --------------------------------------------------------------------------- #
# Assistant
# --------------------------------------------------------------------------- #


class Conversation(Base, TimestampMixin):
    __tablename__ = "conversations"
    __table_args__ = (Index("ix_conversations_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="Untitled")

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan"
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("role in ('user','assistant','system','tool')", name="ck_messages_role"),
        Index("ix_messages_conversation_created", "conversation_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class CodeArtifact(Base):
    __tablename__ = "code_artifacts"
    __table_args__ = (
        UniqueConstraint("conversation_id", "version", name="uq_code_artifacts_version"),
        Index("ix_code_artifacts_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str] = mapped_column(String(32), nullable=False, default="python")
    validation_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unvalidated"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# --------------------------------------------------------------------------- #
# Experiments
# --------------------------------------------------------------------------- #


class ExperimentStatus:
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    BASELINE_RUNNING = "BASELINE_RUNNING"
    BASELINE_DONE = "BASELINE_DONE"
    DECIDED = "DECIDED"
    QUANTUM_RUNNING = "QUANTUM_RUNNING"
    COMPARED = "COMPARED"
    FINALIZED = "FINALIZED"
    FAILED = "FAILED"
    ALL = (
        DRAFT,
        SUBMITTED,
        BASELINE_RUNNING,
        BASELINE_DONE,
        DECIDED,
        QUANTUM_RUNNING,
        COMPARED,
        FINALIZED,
        FAILED,
    )


class Experiment(Base, TimestampMixin):
    __tablename__ = "experiments"
    __table_args__ = (
        CheckConstraint(
            "status in ('DRAFT','SUBMITTED','BASELINE_RUNNING','BASELINE_DONE','DECIDED',"
            "'QUANTUM_RUNNING','COMPARED','FINALIZED','FAILED')",
            name="ck_experiments_status",
        ),
        Index("ix_experiments_tenant_status", "tenant_id", "status"),
        Index("ix_experiments_tenant_created", "tenant_id", "created_at"),
        UniqueConstraint("tenant_id", "id", name="uq_experiments_tenant_id"),
        ForeignKeyConstraint(["tenant_id", "user_id"], ["users.tenant_id", "users.id"], ondelete="CASCADE", name="fk_experiments_tenant_owner"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=ExperimentStatus.DRAFT)
    specification: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class JobType:
    CLASSICAL = "classical"
    QUANTUM = "quantum"
    ALL = (CLASSICAL, QUANTUM)


class JobStatus:
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    ALL = (QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED)


class Job(Base, TimestampMixin):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint("type in ('classical','quantum')", name="ck_jobs_type"),
        CheckConstraint(
            "status in ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED')",
            name="ck_jobs_status",
        ),
        Index("ix_jobs_experiment_type", "experiment_id", "type"),
        UniqueConstraint("tenant_id", "experiment_id", "id", name="uq_jobs_tenant_experiment_id"),
        UniqueConstraint("tenant_id", "id", name="uq_jobs_tenant_id"),
        UniqueConstraint("experiment_id", "type", name="uq_jobs_experiment_type"),
        ForeignKeyConstraint(["tenant_id", "experiment_id"], ["experiments.tenant_id", "experiments.id"], ondelete="CASCADE", name="fk_jobs_tenant_experiment"),
        ForeignKeyConstraint(["tenant_id", "experiment_id", "approval_decision_id"], ["decisions.tenant_id", "decisions.experiment_id", "decisions.id"], name="fk_jobs_tenant_approval"),
        Index("ix_jobs_status", "status"),
        # A quantum job may only exist for an approved decision. This is the
        # database-level twin of decision_engine.require_approval().
        CheckConstraint(
            "type <> 'quantum' OR approval_decision_id IS NOT NULL",
            name="ck_jobs_quantum_requires_approval",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=JobStatus.QUEUED)
    rq_job_id: Mapped[str | None] = mapped_column(String(128))
    configuration: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    approval_decision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id", ondelete="RESTRICT")
    )


class OptimizerRunEvent(Base):
    """Append-only, durable optimizer event envelope."""
    __tablename__ = "optimizer_run_events"
    __table_args__ = (
        UniqueConstraint("job_id", "sequence", name="uq_optimizer_event_job_sequence"),
        UniqueConstraint("job_id", "event_key", name="uq_optimizer_event_job_key"),
        ForeignKeyConstraint(["tenant_id", "experiment_id"], ["experiments.tenant_id", "experiments.id"], name="fk_optimizer_event_tenant_experiment"),
        ForeignKeyConstraint(["tenant_id", "experiment_id", "job_id"], ["jobs.tenant_id", "jobs.experiment_id", "jobs.id"], name="fk_optimizer_event_tenant_job"),
        CheckConstraint("sequence >= 1", name="ck_optimizer_event_sequence"),
        Index("ix_optimizer_event_job_sequence", "job_id", "sequence"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=False)
    experiment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("experiments.id"), nullable=False)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ScientificPilot(Base):
    """Append-only record of an explicitly requested, capped simulator pilot."""
    __tablename__ = "scientific_pilots"
    __table_args__ = (
        UniqueConstraint("experiment_id", "request_hash", name="uq_scientific_pilot_request"),
        ForeignKeyConstraint(["tenant_id", "experiment_id"], ["experiments.tenant_id", "experiments.id"], ondelete="CASCADE", name="fk_scientific_pilots_tenant_experiment"),
        Index("ix_scientific_pilots_experiment", "experiment_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    experiment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(80), nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class DecisionOutcome:
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    INCONCLUSIVE = "INCONCLUSIVE"
    ALL = (APPROVED, REJECTED, INCONCLUSIVE)


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (
        CheckConstraint(
            "outcome in ('APPROVED','REJECTED','INCONCLUSIVE')", name="ck_decisions_outcome"
        ),
        Index("ix_decisions_experiment", "experiment_id"),
        UniqueConstraint("experiment_id", name="uq_decisions_experiment"),
        UniqueConstraint("tenant_id", "experiment_id", "id", name="uq_decisions_tenant_experiment_id"),
        UniqueConstraint("tenant_id", "id", name="uq_decisions_tenant_id"),
        ForeignKeyConstraint(["tenant_id", "experiment_id"], ["experiments.tenant_id", "experiments.id"], ondelete="CASCADE", name="fk_decisions_tenant_experiment"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_codes: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    findings: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class EvidenceStatus:
    DRAFT = "DRAFT"
    FINALIZED = "FINALIZED"
    ALL = (DRAFT, FINALIZED)


class EvidenceRecord(Base):
    __tablename__ = "evidence_records"
    __table_args__ = (
        CheckConstraint("status in ('DRAFT','FINALIZED')", name="ck_evidence_status"),
        UniqueConstraint("experiment_id", "sequence", name="uq_evidence_sequence"),
        ForeignKeyConstraint(["tenant_id", "experiment_id"], ["experiments.tenant_id", "experiments.id"], ondelete="CASCADE", name="fk_evidence_records_tenant_experiment"),
        Index("ix_evidence_experiment", "experiment_id", "sequence"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=EvidenceStatus.DRAFT)
    evidence_version: Mapped[str] = mapped_column(String(16), nullable=False, default="1.0")
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    parent_hash: Mapped[str] = mapped_column(String(80), nullable=False, default="genesis")
    content_hash: Mapped[str | None] = mapped_column(String(80))
    manifest_hash: Mapped[str | None] = mapped_column(String(80))
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RefreshSession(Base):
    __tablename__ = "refresh_sessions"
    __table_args__ = (Index("ix_refresh_sessions_tenant_user", "tenant_id", "user_id"), ForeignKeyConstraint(["tenant_id", "user_id"], ["users.tenant_id", "users.id"], ondelete="CASCADE", name="fk_refresh_sessions_tenant_user"),)
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------- #
# Documentation / RAG
# --------------------------------------------------------------------------- #


class DocumentationChunk(Base):
    __tablename__ = "documentation_chunks"
    __table_args__ = (
        Index("ix_documentation_source_version", "source", "version"),
        Index("ix_documentation_tenant", "tenant_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # NULL tenant_id marks the shared, platform-indexed corpus.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE")
    )
    source: Mapped[str] = mapped_column(String(300), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # pgvector column; declared as a raw type so the model works before the
    # extension is installed in a scratch database.
    embedding: Mapped[Any] = mapped_column(Text, nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    embedding_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_content_md5: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# --------------------------------------------------------------------------- #
# Policies
# --------------------------------------------------------------------------- #


class Policy(Base, TimestampMixin):
    __tablename__ = "policies"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_policies_tenant_code"),
        Index("ix_policies_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    is_hard: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


# --------------------------------------------------------------------------- #
# Audit
# --------------------------------------------------------------------------- #


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    target: Mapped[str | None] = mapped_column(String(200))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


TENANT_SCOPED_TABLES: tuple[str, ...] = (
    "users",
    "conversations",
    "messages",
    "code_artifacts",
    "experiments",
    "jobs",
    "optimizer_run_events",
    "decisions",
    "evidence_records",
    "policies",
    # audit_log gained RLS in migration 0002; included here so the validation
    # sweep in test_validation.py catches any future policy regression.
    "audit_log",
)

__all__ = [
    "TENANT_SCOPED_TABLES",
    "AuditLog",
    "Base",
    "CodeArtifact",
    "Conversation",
    "Decision",
    "DecisionOutcome",
    "DocumentationChunk",
    "EvidenceRecord",
    "EvidenceStatus",
    "Experiment",
    "ExperimentStatus",
    "Job",
    "JobStatus",
    "JobType",
    "Message",
    "OptimizerRunEvent",
    "Policy",
    "Tenant",
    "User",
    "UserRole",
]
