"""The research assistant API: conversations, messages, grounded answers.

Every answer is stored with its citations and its retrieval scores, so a later
reader can see what the assistant was given, not just what it said.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import Principal, require_admin, require_researcher
from app.core.config import settings
from app.core.database import bind_tenant, get_session
from app.models import AuditLog, CodeArtifact, Conversation, Message, Tenant
from app.services.assistant import answer as build_answer
from app.services.retrieval import Passage, retrieve
from app.services.sandbox import SandboxUnavailable, execute_python

logger = logging.getLogger("aether.assistant")
router = APIRouter(prefix="/assistant", tags=["assistant"])


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #


class ConversationCreate(BaseModel):
    title: str = Field(default="Untitled", min_length=1, max_length=300)


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str
    created_at: Any
    message_count: int = 0

    model_config = {"from_attributes": True}


class Citation(BaseModel):
    source: str
    version: str
    ordinal: int
    kind: str


class ClaimOut(BaseModel):
    text: str
    sources: list[Citation]


class MessageOut(BaseModel):
    id: uuid.UUID
    role: str
    content: str
    meta: dict[str, Any] = Field(default_factory=dict)
    created_at: Any


class AskRequest(BaseModel):
    content: str = Field(min_length=1, max_length=8000)


class ProviderConsentUpdate(BaseModel):
    enabled: bool


class ProviderConsentOut(BaseModel):
    enabled: bool


class AskResponse(BaseModel):
    user_message: MessageOut
    assistant_message: MessageOut
    kind: str
    citations: list[Citation]
    generated_by: str
    note: str


class ArtifactOut(BaseModel):
    id: uuid.UUID
    version: int
    language: str
    validation_status: str
    source: str


class ArtifactExecutionOut(BaseModel):
    id: uuid.UUID
    version: int
    validation_status: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_ms: int


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _get_conversation(session: Session, conversation_id: uuid.UUID, principal: Principal) -> Conversation:
    row = session.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.tenant_id == principal.tenant_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="conversation not found")
    return row


def _get_artifact(
    session: Session,
    conversation_id: uuid.UUID,
    artifact_id: uuid.UUID,
    principal: Principal,
) -> CodeArtifact:
    row = session.execute(
        select(CodeArtifact).where(
            CodeArtifact.id == artifact_id,
            CodeArtifact.conversation_id == conversation_id,
            CodeArtifact.tenant_id == principal.tenant_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="artifact not found")
    return row


def _message_out(row: Message) -> MessageOut:
    return MessageOut(
        id=row.id, role=row.role, content=row.content, meta=row.meta or {}, created_at=row.created_at
    )


def _maybe_cite_code(question: str, result):
    """When the question asks for code, offer an artifact — marked unvalidated.

    The model's code is extracted into a stored artifact so it is versioned and
    can later be run by the sandbox, rather than living in the message text.
    """
    wants_code = any(
        w in question.lower() for w in ("code", "snippet", "example", "script", "how do i write")
    )
    if not wants_code or not result.is_grounded:
        return None

    import re

    blocks = re.findall(r"```(?:python)?\n(.*?)```", "\n".join(c.text for c in result.claims), re.S)
    if not blocks:
        return None
    return {"language": "python", "source": blocks[0].strip(), "validation_status": "unvalidated"}


def _model_client():
    """A chat client, or None. None means the extractive answerer is used.

    The key is read from settings at call time so a missing key degrades to a
    usable product instead of an error the user cannot act on.
    """
    if not settings.llm_api_key:
        return None
    try:
        from openai import OpenAI
    except ImportError:  # pragma: no cover - optional dependency
        logger.warning("LLM_API_KEY is set but the openai package is not installed")
        return None
    client = OpenAI(api_key=settings.llm_api_key)
    client._aether_model = settings.llm_model
    return client


def _consented_model_client(session: Session, tenant_id: uuid.UUID):
    """Return a provider client only after an explicit tenant opt-in."""
    consent = session.execute(
        select(Tenant.llm_provider_consent).where(Tenant.id == tenant_id)
    ).scalar_one_or_none()
    if consent is not True:
        return None
    return _model_client()


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@router.get("/provider-consent", response_model=ProviderConsentOut)
def get_provider_consent(
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> ProviderConsentOut:
    bind_tenant(session, principal.tenant_id)
    consent = session.execute(
        select(Tenant.llm_provider_consent).where(Tenant.id == principal.tenant_id)
    ).scalar_one_or_none()
    return ProviderConsentOut(enabled=consent is True)


@router.put("/provider-consent", response_model=ProviderConsentOut)
def update_provider_consent(
    payload: ProviderConsentUpdate,
    principal: Principal = Depends(require_admin),
    session: Session = Depends(get_session),
) -> ProviderConsentOut:
    """Allow only this tenant's admin/owner to opt into external processing."""
    bind_tenant(session, principal.tenant_id)
    tenant = session.execute(
        select(Tenant).where(Tenant.id == principal.tenant_id)
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="tenant not found")
    tenant.llm_provider_consent = payload.enabled
    session.add(AuditLog(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        action="assistant.provider_consent",
        target=str(principal.tenant_id),
        detail={"enabled": payload.enabled},
    ))
    session.commit()
    bind_tenant(session, principal.tenant_id)
    return ProviderConsentOut(enabled=tenant.llm_provider_consent)


@router.post("/conversations", response_model=ConversationOut, status_code=status.HTTP_201_CREATED)
def create_conversation(
    payload: ConversationCreate,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> ConversationOut:
    bind_tenant(session, principal.tenant_id)
    row = Conversation(
        tenant_id=principal.tenant_id, user_id=principal.user_id, title=payload.title
    )
    session.add(row)
    session.commit()
    bind_tenant(session, principal.tenant_id)
    return ConversationOut(
        id=row.id, title=row.title, created_at=row.created_at, message_count=0
    )


@router.get("/conversations", response_model=list[ConversationOut])
def list_conversations(
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[ConversationOut]:
    bind_tenant(session, principal.tenant_id)
    rows = session.execute(
        select(Conversation)
        .where(Conversation.tenant_id == principal.tenant_id)
        .order_by(Conversation.created_at.desc())
        .limit(limit)
    ).scalars().all()

    counts = dict(
        session.execute(
            select(Message.conversation_id, func.count())
            .where(Message.tenant_id == principal.tenant_id)
            .group_by(Message.conversation_id)
        ).all()
    )
    return [
        ConversationOut(
            id=r.id, title=r.title, created_at=r.created_at, message_count=counts.get(r.id, 0)
        )
        for r in rows
    ]


@router.get("/conversations/{conversation_id}/messages", response_model=list[MessageOut])
def list_messages(
    conversation_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> list[MessageOut]:
    bind_tenant(session, principal.tenant_id)
    _get_conversation(session, conversation_id, principal)
    rows = session.execute(
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.tenant_id == principal.tenant_id,
        )
        .order_by(Message.created_at)
    ).scalars().all()
    return [_message_out(r) for r in rows]


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=AskResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_message(
    conversation_id: uuid.UUID,
    payload: AskRequest,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> AskResponse:
    """Ask a question and store both the question and the grounded answer."""
    bind_tenant(session, principal.tenant_id)
    conversation = _get_conversation(session, conversation_id, principal)

    passages: list[Passage] = retrieve(
        session, principal.tenant_id, payload.content, limit=6
    )
    result = build_answer(
        payload.content, passages,
        client=_consented_model_client(session, principal.tenant_id),
    )

    user_row = Message(
        conversation_id=conversation.id,
        tenant_id=principal.tenant_id,
        role="user",
        content=payload.content,
    )
    assistant_row = Message(
        conversation_id=conversation.id,
        tenant_id=principal.tenant_id,
        role="assistant",
        content="\n".join(c.text for c in result.claims) or result.note,
        meta={
            "kind": result.kind,
            "generated_by": result.generated_by,
            "note": result.note,
            "claims": [c.as_dict() for c in result.claims],
            "citations": result.citations(),
            "retrieved": [p.as_dict() for p in result.passages],
        },
    )
    meta = assistant_row.meta
    suggestion = _maybe_cite_code(payload.content, result)
    if suggestion:
        meta["suggested_artifact"] = suggestion
        assistant_row.meta = meta

    session.add(user_row)
    session.add(assistant_row)
    if conversation.title in ("Untitled", ""):
        conversation.title = payload.content[:80]
    session.commit()
    bind_tenant(session, principal.tenant_id)

    return AskResponse(
        user_message=_message_out(user_row),
        assistant_message=_message_out(assistant_row),
        kind=result.kind,
        citations=[Citation(**c) for c in result.citations()],
        generated_by=result.generated_by,
        note=result.note,
    )


@router.post(
    "/conversations/{conversation_id}/artifacts",
    response_model=ArtifactOut,
    status_code=status.HTTP_201_CREATED,
)
def save_artifact(
    conversation_id: uuid.UUID,
    payload: dict[str, Any],
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> ArtifactOut:
    """Version a code artifact from a conversation.

    An artifact is always created ``unvalidated``. Nothing in the platform sets a
    stronger status except the sandbox, so a generated program can never be
    presented as tested before it has run.
    """
    source = str(payload.get("source") or "").strip()
    if not source:
        raise HTTPException(status_code=422, detail="source is required")

    bind_tenant(session, principal.tenant_id)
    _get_conversation(session, conversation_id, principal)

    latest = session.execute(
        select(func.max(CodeArtifact.version)).where(
            CodeArtifact.conversation_id == conversation_id,
            CodeArtifact.tenant_id == principal.tenant_id,
        )
    ).scalar()

    row = CodeArtifact(
        conversation_id=conversation_id,
        tenant_id=principal.tenant_id,
        version=int(latest or 0) + 1,
        source=source,
        language=str(payload.get("language") or "python"),
        validation_status="unvalidated",
    )
    session.add(row)
    session.commit()
    bind_tenant(session, principal.tenant_id)
    return ArtifactOut(
        id=row.id,
        version=row.version,
        language=row.language,
        validation_status=row.validation_status,
        source=row.source,
    )


@router.get(
    "/conversations/{conversation_id}/artifacts/{artifact_id}",
    response_model=ArtifactOut,
)
def get_artifact(
    conversation_id: uuid.UUID,
    artifact_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> ArtifactOut:
    bind_tenant(session, principal.tenant_id)
    _get_conversation(session, conversation_id, principal)
    row = _get_artifact(session, conversation_id, artifact_id, principal)
    return ArtifactOut(
        id=row.id,
        version=row.version,
        language=row.language,
        validation_status=row.validation_status,
        source=row.source,
    )


@router.post(
    "/conversations/{conversation_id}/artifacts/{artifact_id}/execute",
    response_model=ArtifactExecutionOut,
)
def execute_artifact(
    conversation_id: uuid.UUID,
    artifact_id: uuid.UUID,
    principal: Principal = Depends(require_researcher),
    session: Session = Depends(get_session),
) -> ArtifactExecutionOut:
    """Run a saved artifact in the disposable container sandbox.

    The artifact remains ``unvalidated`` unless the container actually ran and
    exited cleanly. If Docker or the sandbox image is unavailable, the call
    returns 503 and the artifact stays ``unvalidated``; there is no host-side
    fallback.
    """
    bind_tenant(session, principal.tenant_id)
    _get_conversation(session, conversation_id, principal)
    artifact = _get_artifact(session, conversation_id, artifact_id, principal)

    if artifact.language.lower() != "python":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"unsupported artifact language {artifact.language!r}; only python is supported",
        )

    try:
        result = execute_python(artifact.source)
    except SandboxUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc

    validation_status = "validated" if result.passed else "failed"
    artifact.validation_status = validation_status
    session.add(
        AuditLog(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            action="artifact.execute",
            target=str(artifact.id),
            detail={
                "validation_status": validation_status,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "duration_ms": result.duration_ms,
            },
        )
    )
    session.commit()
    bind_tenant(session, principal.tenant_id)

    return ArtifactExecutionOut(
        id=artifact.id,
        version=artifact.version,
        validation_status=validation_status,
        exit_code=result.exit_code,
        stdout=result.stdout,
        stderr=result.stderr,
        timed_out=result.timed_out,
        duration_ms=result.duration_ms,
    )
