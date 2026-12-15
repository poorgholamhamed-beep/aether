"""Tests for canonical serialization, hashing, chaining and immutability."""

from __future__ import annotations

import copy

import pytest

from app.services.evidence import (
    GENESIS,
    EvidenceError,
    IntegrityViolation,
    RecordFinalized,
    assert_mutable,
    build_record,
    canonical_json,
    digest,
    verify_chain,
    verify_persisted_metadata,
    verify_record,
)

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def environment() -> dict:
    return {
        "platform_version": "0.1.0",
        "python_version": "3.12.4",
        "qiskit_version": "1.2.0",
        "aer_version": "0.15.1",
        "simulator": "aer_simulator",
        "noise_model": "none",
        "git_commit": "ceef9bb",
    }


def sections(**over) -> dict:
    base = {
        "specification": {"name": "triangle maxcut", "constraints": []},
        "instance": {"n_nodes": 3, "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]]},
        "baseline": {"cut_value": 2.0, "exact": True, "method": "networkx_exact"},
        "candidate": {"qubits": 3, "depth": 12, "shots": 4096},
        "decision": {"outcome": "APPROVED", "policy_version": "1.0"},
        "quantum_run": {"cut_value": 2.0, "shots": 4096},
        "comparison": {"verdict": "parity"},
        "environment": environment(),
    }
    base.update(over)
    return base


def record(parent_hash: str = GENESIS, **over):
    kwargs = dict(
        experiment_id="exp-1",
        tenant_id="tenant-1",
        created_at="2026-12-12T00:00:00Z",
        policy_version="1.0",
        sections=sections(**over),
        parent_hash=parent_hash,
    )
    kwargs.update({k: v for k, v in over.items() if k in {"experiment_id", "tenant_id"}})
    kwargs["sections"] = sections(**{k: v for k, v in over.items() if k not in {"experiment_id", "tenant_id"}})
    return build_record(**kwargs)


# --------------------------------------------------------------------------- #
# 1. Canonical serialization
# --------------------------------------------------------------------------- #


def test_key_order_does_not_change_the_digest():
    a = {"b": 1, "a": {"z": 2, "y": [1, 2]}}
    b = {"a": {"y": [1, 2], "z": 2}, "b": 1}
    assert canonical_json(a) == canonical_json(b)
    assert digest(a) == digest(b)


def test_no_insignificant_whitespace():
    assert canonical_json({"a": 1, "b": [1, 2]}) == '{"a":1,"b":[1,2]}'


def test_one_changed_value_changes_the_digest():
    assert digest({"a": 1}) != digest({"a": 2})
    assert digest({"a": 1}) != digest({"a": 1, "b": None})


def test_null_is_distinct_from_absent():
    assert digest({"a": None}) != digest({})


def test_nfc_normalization():
    composed = "caf\u00e9"
    decomposed = "cafe\u0301"
    assert composed != decomposed
    assert digest({"s": composed}) == digest({"s": decomposed})


def test_unordered_set_is_sorted():
    assert digest({"s": {3, 1, 2}}) == digest({"s": {1, 2, 3}})


def test_non_finite_numbers_refused():
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(EvidenceError):
            canonical_json({"x": bad})


def test_digest_format():
    d = digest({"a": 1})
    assert d.startswith("sha256:")
    assert len(d) == len("sha256:") + 64
    assert d == d.lower()


# --------------------------------------------------------------------------- #
# 2. Record construction and validation
# --------------------------------------------------------------------------- #


def test_record_hashes_are_stable_across_key_order():
    r1 = record()
    shuffled = sections()
    reordered = {k: shuffled[k] for k in reversed(list(shuffled))}
    r2 = build_record(
        experiment_id="exp-1",
        tenant_id="tenant-1",
        created_at="2026-12-12T00:00:00Z",
        policy_version="1.0",
        sections=reordered,
    )
    assert r1.content_hash == r2.content_hash
    assert r1.manifest_hash == r2.manifest_hash


def test_content_hash_covers_sections_only():
    r = record()
    assert r.content_hash == digest(dict(r.sections))
    assert r.content_hash != r.manifest_hash


def test_manifest_hash_changes_with_parent_but_content_hash_does_not():
    r1 = record()
    r2 = record(parent_hash=r1.manifest_hash)
    assert r1.content_hash == r2.content_hash
    assert r1.manifest_hash != r2.manifest_hash


def test_missing_section_rejected():
    bad = sections()
    del bad["quantum_run"]
    with pytest.raises(EvidenceError, match="quantum_run"):
        build_record(
            experiment_id="exp-1",
            tenant_id="tenant-1",
            created_at="2026-12-12T00:00:00Z",
            policy_version="1.0",
            sections=bad,
        )


def test_incomplete_environment_rejected():
    env = environment()
    del env["git_commit"]
    bad = sections(environment=env)
    with pytest.raises(EvidenceError, match="git_commit"):
        build_record(
            experiment_id="exp-1",
            tenant_id="tenant-1",
            created_at="2026-12-12T00:00:00Z",
            policy_version="1.0",
            sections=bad,
        )


def test_bad_parent_hash_rejected():
    with pytest.raises(EvidenceError):
        record(parent_hash="not-a-hash")


# --------------------------------------------------------------------------- #
# 3. Verification and tampering
# --------------------------------------------------------------------------- #


def test_roundtrip_verifies():
    payload = record().to_dict()
    verify_record(payload)


def test_tampered_section_fails_verification():
    payload = record().to_dict()
    payload["sections"]["quantum_run"]["cut_value"] = 2.5
    with pytest.raises(IntegrityViolation, match="content_hash"):
        verify_record(payload)


def test_tampered_hash_fails_verification():
    payload = record().to_dict()
    payload["manifest_hash"] = "sha256:" + "0" * 64
    with pytest.raises(IntegrityViolation, match="manifest_hash"):
        verify_record(payload)


def test_missing_field_fails_verification():
    payload = record().to_dict()
    del payload["content_hash"]
    with pytest.raises(IntegrityViolation, match="content_hash"):
        verify_record(payload)


def test_persisted_metadata_matching_manifest_verifies():
    payload = record().to_dict()
    persisted = {
        field: payload[field]
        for field in (
            "experiment_id",
            "tenant_id",
            "evidence_version",
            "policy_version",
            "parent_hash",
            "content_hash",
            "manifest_hash",
        )
    }
    verify_persisted_metadata(payload, persisted)


@pytest.mark.parametrize(
    "field",
    [
        "experiment_id",
        "tenant_id",
        "evidence_version",
        "policy_version",
        "parent_hash",
        "content_hash",
        "manifest_hash",
    ],
)
def test_persisted_metadata_tampering_fails_verification(field):
    payload = record().to_dict()
    persisted = {
        name: payload[name]
        for name in (
            "experiment_id",
            "tenant_id",
            "evidence_version",
            "policy_version",
            "parent_hash",
            "content_hash",
            "manifest_hash",
        )
    }
    persisted[field] = f"tampered:{persisted[field]}"
    with pytest.raises(IntegrityViolation, match=f"{field} mismatch"):
        verify_persisted_metadata(payload, persisted)


# --------------------------------------------------------------------------- #
# 4. Chain integrity
# --------------------------------------------------------------------------- #


def make_chain(n: int = 4) -> list[dict]:
    payloads: list[dict] = []
    parent = GENESIS
    for i in range(n):
        r = record(parent_hash=parent, comparison={"verdict": f"step-{i}"})
        payloads.append(r.to_dict())
        parent = r.manifest_hash
    return payloads


def test_valid_chain_verifies():
    verify_chain(make_chain())


def test_empty_chain_is_fine():
    verify_chain([])


def test_mutating_record_n_breaks_n_and_later():
    chain = make_chain(4)
    chain[1]["sections"]["comparison"]["verdict"] = "forged"
    with pytest.raises(IntegrityViolation):
        verify_chain(chain)


def test_removing_a_record_breaks_the_chain():
    chain = make_chain(4)
    del chain[1]
    with pytest.raises(IntegrityViolation):
        verify_chain(chain)


def test_reordering_records_breaks_the_chain():
    chain = make_chain(3)
    chain[1], chain[2] = chain[2], chain[1]
    with pytest.raises(IntegrityViolation):
        verify_chain(chain)


def test_first_record_must_be_genesis():
    chain = make_chain(2)
    with pytest.raises(IntegrityViolation, match="genesis"):
        verify_chain(chain[1:])


def test_chain_spanning_two_experiments_refused():
    chain = make_chain(2)
    chain[1]["experiment_id"] = "exp-2"
    # Rebuild so the hash itself is internally consistent, then check the guard.
    rebuilt = record(experiment_id="exp-2", parent_hash=chain[0]["manifest_hash"]).to_dict()
    with pytest.raises(IntegrityViolation, match="more than one experiment"):
        verify_chain([chain[0], rebuilt])


# --------------------------------------------------------------------------- #
# 5. Immutability helper
# --------------------------------------------------------------------------- #


def test_draft_is_mutable():
    assert_mutable("DRAFT")


def test_finalized_is_not_mutable():
    with pytest.raises(RecordFinalized):
        assert_mutable("FINALIZED")


def test_record_object_is_frozen():
    r = record()
    with pytest.raises(Exception):
        r.parent_hash = GENESIS  # type: ignore[misc]


def test_to_dict_returns_a_copy():
    r = record()
    payload = r.to_dict()
    original = copy.deepcopy(payload)
    payload["sections"]["baseline"]["cut_value"] = 99.0
    assert r.sections["baseline"]["cut_value"] == 2.0
    assert payload != original
