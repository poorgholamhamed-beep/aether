"""Aether evidence service.

Canonical serialization, hashing, chaining and immutability checks for evidence
records. Pure: no database, no network, no clock (callers pass ``created_at``).

See ``DECISION_AND_EVIDENCE.md`` sections 7 and 8 for the normative rules.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping

EVIDENCE_VERSION = "1.0"
GENESIS = "genesis"
HASH_PREFIX = "sha256:"

REQUIRED_SECTIONS: tuple[str, ...] = (
    "specification",
    "instance",
    "baseline",
    "candidate",
    "decision",
    "quantum_run",
    "comparison",
    "environment",
)

_REQUIRED_ENVIRONMENT_KEYS: tuple[str, ...] = (
    "platform_version",
    "python_version",
    "qiskit_version",
    "aer_version",
    "simulator",
    "noise_model",
    "git_commit",
)


class EvidenceError(ValueError):
    """An evidence record cannot be built or verified."""


class IntegrityViolation(EvidenceError):
    """A record or chain fails verification."""


# --------------------------------------------------------------------------- #
# Canonical serialization (rules 1-7)
# --------------------------------------------------------------------------- #


def _normalize(value: Any) -> Any:
    """Recursively put a value into canonical shape."""
    if value is None or isinstance(value, (bool, int, str)):
        if isinstance(value, str):
            return unicodedata.normalize("NFC", value)
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise EvidenceError("NaN and Infinity are not serializable evidence")
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k in value:
            if not isinstance(k, str):
                raise EvidenceError(f"evidence keys must be strings, got {type(k).__name__}")
            out[unicodedata.normalize("NFC", k)] = _normalize(value[k])
        return out
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    if isinstance(value, (set, frozenset)):
        items = [_normalize(v) for v in value]
        # Sets are unordered by definition: sort by canonical form.
        return sorted(items, key=canonical_json)
    raise EvidenceError(f"unsupported evidence value: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Rule 1-6: UTF-8-safe, key-sorted, whitespace-free JSON text."""
    return json.dumps(
        _normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def digest(value: Any) -> str:
    """`sha256:` + lowercase hex of the canonical form of ``value``."""
    return HASH_PREFIX + hashlib.sha256(canonical_bytes(value)).hexdigest()


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EvidenceRecord:
    """A finalized evidence record. Immutable by construction."""

    experiment_id: str
    tenant_id: str
    created_at: str
    parent_hash: str
    policy_version: str
    sections: Mapping[str, Any]
    evidence_version: str = EVIDENCE_VERSION

    @property
    def content_hash(self) -> str:
        return digest(dict(self.sections))

    @property
    def manifest_hash(self) -> str:
        return digest(self._manifest_payload())

    def _manifest_payload(self) -> dict[str, Any]:
        return {
            "evidence_version": self.evidence_version,
            "experiment_id": self.experiment_id,
            "tenant_id": self.tenant_id,
            "created_at": self.created_at,
            "parent_hash": self.parent_hash,
            "policy_version": self.policy_version,
            "sections": dict(self.sections),
            "content_hash": self.content_hash,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._manifest_payload()
        payload["manifest_hash"] = self.manifest_hash
        # Return a deep copy so callers can never mutate this record's sections.
        return copy.deepcopy(payload)


def build_record(
    *,
    experiment_id: str,
    tenant_id: str,
    created_at: str,
    policy_version: str,
    sections: Mapping[str, Any],
    parent_hash: str = GENESIS,
) -> EvidenceRecord:
    """Build and validate a record.

    Missing sections and an incomplete environment are validation failures: a
    record that cannot reproduce its run is not evidence.
    """
    missing = [s for s in REQUIRED_SECTIONS if s not in sections]
    if missing:
        raise EvidenceError(f"missing evidence sections: {', '.join(missing)}")

    env = sections.get("environment")
    if not isinstance(env, Mapping):
        raise EvidenceError("environment section must be an object")
    missing_env = [k for k in _REQUIRED_ENVIRONMENT_KEYS if k not in env]
    if missing_env:
        raise EvidenceError(f"incomplete environment: {', '.join(missing_env)}")

    if parent_hash != GENESIS and not (
        parent_hash.startswith(HASH_PREFIX) and len(parent_hash) == len(HASH_PREFIX) + 64
    ):
        raise EvidenceError("parent_hash must be 'genesis' or a sha256 digest")

    record = EvidenceRecord(
        experiment_id=experiment_id,
        tenant_id=tenant_id,
        created_at=created_at,
        parent_hash=parent_hash,
        policy_version=policy_version,
        sections=dict(sections),
    )
    # Force canonicalization now so a bad value fails at build time, not at read.
    record.manifest_hash
    return record


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #


def verify_record(payload: Mapping[str, Any]) -> None:
    """Recompute hashes from the payload and raise on any mismatch."""
    required = (
        "evidence_version",
        "experiment_id",
        "tenant_id",
        "created_at",
        "parent_hash",
        "policy_version",
        "sections",
        "content_hash",
        "manifest_hash",
    )
    missing = [k for k in required if k not in payload]
    if missing:
        raise IntegrityViolation(f"record missing fields: {', '.join(missing)}")

    record = build_record(
        experiment_id=payload["experiment_id"],
        tenant_id=payload["tenant_id"],
        created_at=payload["created_at"],
        policy_version=payload["policy_version"],
        sections=payload["sections"],
        parent_hash=payload["parent_hash"],
    )
    if payload["evidence_version"] != record.evidence_version:
        raise IntegrityViolation(
            f"evidence_version mismatch: stored {payload['evidence_version']}, "
            f"expected {record.evidence_version}"
        )
    if record.content_hash != payload["content_hash"]:
        raise IntegrityViolation(
            f"content_hash mismatch: stored {payload['content_hash']}, computed {record.content_hash}"
        )
    if record.manifest_hash != payload["manifest_hash"]:
        raise IntegrityViolation(
            f"manifest_hash mismatch: stored {payload['manifest_hash']}, computed {record.manifest_hash}"
        )


def verify_persisted_metadata(
    payload: Mapping[str, Any], persisted: Mapping[str, Any]
) -> None:
    """Verify duplicated database columns against the manifest and its hashes."""
    fields = (
        "experiment_id",
        "tenant_id",
        "evidence_version",
        "policy_version",
        "parent_hash",
        "content_hash",
        "manifest_hash",
    )
    for field in fields:
        if field not in payload or field not in persisted:
            raise IntegrityViolation(f"{field} missing from persisted evidence metadata")
        manifest_value = payload[field]
        stored_value = persisted[field]
        if field in {"experiment_id", "tenant_id"}:
            manifest_value = str(manifest_value) if manifest_value is not None else None
            stored_value = str(stored_value) if stored_value is not None else None
        if stored_value != manifest_value:
            raise IntegrityViolation(
                f"{field} mismatch between persisted evidence row and manifest"
            )
    verify_record(payload)


def verify_chain(payloads: list[Mapping[str, Any]]) -> None:
    """Verify every record and every link.

    The first record must have parent_hash 'genesis'; each later record must
    point at its predecessor's manifest_hash. Records must belong to one experiment.
    """
    if not payloads:
        return

    experiment_ids = {p.get("experiment_id") for p in payloads}
    if len(experiment_ids) > 1:
        raise IntegrityViolation("chain spans more than one experiment")

    previous: str | None = None
    for index, payload in enumerate(payloads):
        verify_record(payload)
        if index == 0:
            if payload["parent_hash"] != GENESIS:
                raise IntegrityViolation("first record in a chain must have parent_hash 'genesis'")
        elif payload["parent_hash"] != previous:
            raise IntegrityViolation(
                f"record {index} does not link to its predecessor: "
                f"parent_hash {payload['parent_hash']} != {previous}"
            )
        previous = payload["manifest_hash"]


# --------------------------------------------------------------------------- #
# Immutability helpers (application layer; the DB trigger is the real guard)
# --------------------------------------------------------------------------- #


class RecordFinalized(EvidenceError):
    """An attempt to change a finalized record."""


def assert_mutable(current_status: str) -> None:
    if current_status != "DRAFT":
        raise RecordFinalized(f"record is {current_status} and cannot be changed")


__all__ = [
    "EVIDENCE_VERSION",
    "GENESIS",
    "EvidenceError",
    "EvidenceRecord",
    "IntegrityViolation",
    "RecordFinalized",
    "assert_mutable",
    "build_record",
    "canonical_bytes",
    "canonical_json",
    "digest",
    "verify_chain",
    "verify_persisted_metadata",
    "verify_record",
]
