"""Private V1 Memory write-ahead contract. The codec provides framing only.

Only the fixed audit fields in MutationAuditV1 are suitable for audit. They
still reveal that a Memory operation occurred. Owner binding, storage revision
and keyed comparison evidence belong in authenticated, account-private custody.
Never log the encoded journal, even when it contains only a terminal outcome.

V1 uses big-endian integers. Its header contains the magic, version, 16-byte
owner namespace and uint64 revision. Nonzero revisions append a 16-byte random
operation ID and one byte each for kind and stage. Intents append a presence
byte, a 32-byte prior storage revision (zero-filled for absence), and two
32-byte HMAC commitments. No serialized field carries a replay payload.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from enum import Enum, IntEnum
import hmac
import re
from struct import Struct
from typing import NoReturn, Protocol

from .contracts import MemoryContractError, _identifier
from .snapshot_codec import memory_snapshot_to_json_v1
from .storage_snapshot import MemoryStorageSnapshotV1


_MAGIC = b"NYMEMJNL"
_VERSION = 1
_HEADER = Struct(">8sB16sQ")
_AUDIT = Struct(">16sBB")
_EVIDENCE = Struct(">B32s32s32s")
_REVISION = re.compile(r"[0-9a-f]{64}")
_ABSENT = bytes(32)
_DOMAIN = b"Nayeon.Memory.MutationJournal.V1 snapshot\x00"
MAX_JOURNAL_BYTES = _HEADER.size + _AUDIT.size + _EVIDENCE.size
_MAX_REVISION = (1 << 64) - 2  # Reserve a terminal revision for every claim.


class MutationKind(IntEnum):
    SAVE = 1
    CORRECT = 2
    REMOVE = 3
    CLEAR = 4


class MutationStage(IntEnum):
    INTENT = 1
    APPLIED = 2
    WRITE_REJECTED = 3
    PRIOR_OBSERVED = 4
    TARGET_OBSERVED = 5


def _invalid() -> NoReturn:
    raise MemoryContractError("Invalid Memory mutation journal") from None


@dataclass(frozen=True, slots=True)
class MutationAuditV1:
    """Nonsecret operation metadata. IDs are random, independent of Memory data."""

    operation_id: str
    operation: MutationKind
    stage: MutationStage

    def __post_init__(self) -> None:
        _identifier(self.operation_id)
        if type(self.operation) is not MutationKind or type(self.stage) is not MutationStage:
            _invalid()


@dataclass(frozen=True, slots=True, repr=False)
class MutationEvidenceV1:
    prior_revision: str | None
    prior_commitment: bytes
    target_commitment: bytes

    def __post_init__(self) -> None:
        _revision_bytes(self.prior_revision)
        if (not _valid_commitment(self.prior_commitment)
                or not _valid_commitment(self.target_commitment)
                or hmac.compare_digest(self.prior_commitment, self.target_commitment)):
            _invalid()


@dataclass(frozen=True, slots=True, repr=False)
class MutationJournalV1:
    """One account slot, initially revision zero, then alternating intent/terminal.

    A terminal slot retains only the most recent outcome. It is not audit history.
    The private port must authenticate and serialize all transitions.
    """

    owner_namespace: str
    revision: int = 0
    audit: MutationAuditV1 | None = None
    evidence: MutationEvidenceV1 | None = None

    def __post_init__(self) -> None:
        _identifier(self.owner_namespace)
        if type(self.revision) is not int or not 0 <= self.revision <= _MAX_REVISION:
            _invalid()
        if self.revision == 0:
            if self.audit is not None or self.evidence is not None:
                _invalid()
            return
        if type(self.audit) is not MutationAuditV1:
            _invalid()
        self.audit.__post_init__()
        if self.revision % 2:
            if (self.audit.stage is not MutationStage.INTENT
                    or type(self.evidence) is not MutationEvidenceV1):
                _invalid()
            self.evidence.__post_init__()
        elif self.audit.stage is MutationStage.INTENT or self.evidence is not None:
            _invalid()

    def claim(self, audit: MutationAuditV1, evidence: MutationEvidenceV1) -> MutationJournalV1:
        if (type(audit) is not MutationAuditV1 or self.evidence is not None
                or (self.audit is not None and self.audit.operation_id == audit.operation_id)):
            _invalid()
        return MutationJournalV1(self.owner_namespace, self.revision + 1, audit, evidence)

    def finish(self, stage: MutationStage) -> MutationJournalV1:
        if self.evidence is None or self.audit is None:
            _invalid()
        return MutationJournalV1(self.owner_namespace, self.revision + 1,
                                 replace(self.audit, stage=stage))


def _revision_bytes(revision: str | None) -> bytes:
    if revision is None:
        return _ABSENT
    if type(revision) is not str or not _REVISION.fullmatch(revision):
        _invalid()
    return bytes.fromhex(revision)


def _valid_commitment(value: object) -> bool:
    return type(value) is bytes and len(value) == 32


def encode_mutation_journal_v1(state: MutationJournalV1) -> bytes:
    if type(state) is not MutationJournalV1:
        _invalid()
    try:
        state.__post_init__()
    except AttributeError:
        _invalid()
    encoded = _HEADER.pack(_MAGIC, _VERSION, bytes.fromhex(state.owner_namespace), state.revision)
    if state.audit is not None:
        encoded += _AUDIT.pack(bytes.fromhex(state.audit.operation_id), state.audit.operation,
                               state.audit.stage)
    if state.evidence is not None:
        evidence = state.evidence
        encoded += _EVIDENCE.pack(evidence.prior_revision is not None,
                                  _revision_bytes(evidence.prior_revision),
                                  evidence.prior_commitment, evidence.target_commitment)
    return encoded


def decode_mutation_journal_v1(blob: bytes, *, owner_namespace: str) -> MutationJournalV1:
    _identifier(owner_namespace)
    audit_end = _HEADER.size + _AUDIT.size
    if type(blob) is not bytes or len(blob) not in (_HEADER.size, audit_end, MAX_JOURNAL_BYTES):
        _invalid()
    magic, version, owner, revision = _HEADER.unpack_from(blob)
    if magic != _MAGIC or version != _VERSION or owner.hex() != owner_namespace:
        _invalid()
    audit = evidence = None
    if len(blob) >= audit_end:
        operation_id, operation, stage = _AUDIT.unpack_from(blob, _HEADER.size)
        try:
            audit = MutationAuditV1(operation_id.hex(), MutationKind(operation), MutationStage(stage))
        except ValueError:
            _invalid()
    if len(blob) == MAX_JOURNAL_BYTES:
        present, prior_revision, prior, target = _EVIDENCE.unpack_from(blob, audit_end)
        if present not in (0, 1) or (present == 0 and prior_revision != _ABSENT):
            _invalid()
        evidence = MutationEvidenceV1(prior_revision.hex() if present else None, prior, target)
    return MutationJournalV1(owner_namespace, revision, audit, evidence)


def snapshot_commitment_v1(key: bytes, *, owner_namespace: str, audit: MutationAuditV1,
                           prior_revision: str | None, snapshot: MemoryStorageSnapshotV1) -> bytes:
    """Trusted port helper. Custody supplies an independent protected 32-byte key."""
    if (type(key) is not bytes or len(key) != 32 or key == _ABSENT
            or type(audit) is not MutationAuditV1):
        _invalid()
    audit.__post_init__()
    if audit.stage is not MutationStage.INTENT:
        _invalid()
    revision = _revision_bytes(prior_revision)
    canonical = memory_snapshot_to_json_v1(snapshot, owner_namespace=owner_namespace)
    mac = hmac.new(key, _DOMAIN, "sha256")
    mac.update(bytes.fromhex(owner_namespace))
    mac.update(bytes.fromhex(audit.operation_id))
    mac.update(bytes([audit.operation, prior_revision is not None]))
    mac.update(revision)
    mac.update(canonical)
    return mac.digest()


class JournalBusy(Exception):
    """The account guard is held by another turn."""


class JournalRejected(Enum):
    CONFLICT = "conflict"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True, repr=False)
class JournalDurableAckV1:
    # Trusted assertion of durable publication of these exact V1 bytes.
    encoded_state: bytes


class _JournalTurn(Protocol):
    def load(self) -> bytes | None:
        """Return authenticated current bytes. None means missing, never initialized.

        Unreadable, corrupt, stale or ambiguous custody must fail closed.
        """

    def commitment(self, audit: MutationAuditV1, *, prior_revision: str | None,
                   snapshot: MemoryStorageSnapshotV1) -> bytes:
        """Compute snapshot_commitment_v1 with this account's protected key."""

    def publish(self, encoded_state: bytes, *, expected_revision: int
                ) -> JournalDurableAckV1 | JournalRejected:
        """Atomically compare the revision and publish the exact legal next state.

        Verify the bound account and transition, including the same operation
        ID and kind on finish. Commit the audit stage with the state. A rejection
        certifies no publication by this call. Raise on unknown publication or
        durability. Missing custody cannot be initialized by this method.

        A terminal ack covers journal publication. The host must qualify that
        the observed snapshot cannot regress behind the outcome within the
        supported crash domain. A visibility check alone cannot qualify power
        loss, rollback, or restore from backup.
        """


class _MutationJournalPort(Protocol):
    def guard(self, owner_namespace: str) -> AbstractContextManager[_JournalTurn]:
        """Bind to authenticated account custody and acquire exclusive ownership.

        All participating writers and reconcilers share this guard across
        processes, through snapshot effect, readback and journal publication.
        A new guard must establish that the previous turn cannot still write or
        complete deferred work, including after abandonment. The snapshot port
        must keep compare-and-swap and must complete synchronously. Never suppress
        exceptions. A guard cannot be revoked or stolen from a live writer.
        Initial provisioning and rollback detection have to come from custody.
        Independent admission is still required by the owner.
        """
