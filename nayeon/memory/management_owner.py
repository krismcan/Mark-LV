"""Memory management orchestration for a trusted local host, exercised with fakes.

There is no production composition. Only the injecting host can attest to its
admission checks, owner tenure, displayed review and event provenance. A test
invocation of a review callback is synthetic and supplies no human consent.
Remove and clear change the logical snapshot. Readback establishes current
visibility, with no guarantee of secure erasure, rollback detection or
power-loss durability.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import hmac
import re
from threading import current_thread
from typing import Callable, NamedTuple, Protocol, cast
from uuid import uuid4

from .consent_draft import (
    MemoryClearConsentDraftV1,
    MemoryConsentDraftV1,
    MemoryCorrectConsentDraftV1,
    MemoryRemoveConsentDraftV1,
    MemorySaveConsentDraftV1,
)
from .contracts import (
    SCHEMA_VERSION,
    DurableMemoryRecordV1,
    MemoryDraftV1,
    Sensitivity,
    _identifier,
    _time,
)
from .lifecycle import (
    _expected_record,
    _validated_snapshot,
    add_memory_record_v1,
    correct_memory_record_v1,
    remove_memory_record_v1,
)
from .mutation_journal import (
    JournalBusy,
    JournalDurableAckV1,
    JournalRejected,
    MutationAuditV1,
    MutationEvidenceV1,
    MutationJournalV1,
    MutationKind,
    MutationStage,
    _JournalTurn,
    _MutationJournalPort,
    _valid_commitment,
    decode_mutation_journal_v1,
    encode_mutation_journal_v1,
)
from .storage_snapshot import MemoryStorageSnapshotV1
from .windows_snapshot_store import WindowsSnapshotLoadResultV1, WindowsSnapshotStoreStatus


_REVIEW_NS = 30_000_000_000
_REVISION = re.compile(r"[0-9a-f]{64}")


class MemoryManagementOperation(Enum):
    INSPECT = "inspect"
    SAVE = "save"
    CORRECT = "correct"
    REMOVE = "remove"
    CLEAR = "clear"


class MemoryManagementStatus(Enum):
    INSPECTED = "inspected"
    PREPARED = "prepared"
    CANCELLED = "cancelled"
    APPLIED = "applied"
    NO_CHANGE = "no_change"
    REFUSED = "refused"
    BUSY = "busy"
    STALE = "stale"
    OWNER_CHANGED = "owner_changed"
    EXPIRED = "expired"
    WRONG_THREAD = "wrong_thread"
    REENTRANT = "reentrant"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    TARGET_OBSERVED = "target_observed"
    PRIOR_OBSERVED = "prior_observed"


@dataclass(frozen=True, slots=True)
class MemoryManagementResultV1:
    status: MemoryManagementStatus
    snapshot: MemoryStorageSnapshotV1 | None = field(default=None, repr=False)
    snapshot_revision: str | None = field(default=None, repr=False)
    session: object | None = field(default=None, repr=False)


class _ReviewedRecord(NamedTuple):
    record_id: str
    revision: int
    text: str
    expires_at_utc: int

    def __repr__(self) -> str:
        return "<reviewed Memory record>"


class _Review(NamedTuple):
    # Tuple storage keeps even the nested, host-visible data immutable.
    operation: MemoryManagementOperation
    owner_namespace: str
    snapshot_revision: str | None
    affected_records: tuple[_ReviewedRecord, ...]
    proposed_record_id: str | None
    proposed_text: str | None
    captured_at_utc: int | None
    expires_at_utc: int | None

    def __repr__(self) -> str:
        return "<Memory management review>"


@dataclass(frozen=True, slots=True, repr=False)
class _AdmittedOwner:
    namespace: str
    tenure: object


class _TrustedHost(Protocol):
    def admitted_owner(self, operation: MemoryManagementOperation) -> _AdmittedOwner | None:
        """Check local permission and policy without dispatching events.

        The host keeps the same tenure object during continuous ownership and
        retires it when ownership ends, even if the same namespace returns.
        """

    def review(self, preview: _Review, *, confirm: Callable[[], None],
               cancel: Callable[[], None]) -> None:
        """Present this exact review and use the corresponding event callback.

        Callbacks are scoped to this call. Returning a value conveys no decision.
        A future real host must bind them to the live view and genuine events.
        """


class _JournalHost(_TrustedHost, Protocol):
    def admitted_reconciliation_owner(self, operation: MemoryManagementOperation, *,
                                      operation_id: str) -> _AdmittedOwner | None:
        """Admit explicit recovery of this operation in the current local turn.

        The host must establish fresh permission, policy and local event
        provenance for readback and terminal audit publication. Admission to
        inspect or to perform the original mutation does not grant recovery.
        """


class _SnapshotStore(Protocol):
    # The injected port must enforce owner and revision/absence at publication.
    def load(self) -> WindowsSnapshotLoadResultV1: ...

    def create(self, snapshot: MemoryStorageSnapshotV1) -> WindowsSnapshotStoreStatus: ...

    def update(self, snapshot: MemoryStorageSnapshotV1, *,
               expected_revision: str) -> WindowsSnapshotStoreStatus: ...


@dataclass(frozen=True, slots=True, repr=False)
class _Observation:
    owner: _AdmittedOwner
    snapshot: MemoryStorageSnapshotV1
    revision: str | None


@dataclass(frozen=True, slots=True, repr=False)
class _Session:
    handle: object
    started_ns: int
    prior: _Observation
    draft: MemoryConsentDraftV1
    preview: _Review
    journal_revision: int | None


@dataclass(frozen=True, slots=True, repr=False)
class _UncertainWrite:
    prior: _Observation
    target: MemoryStorageSnapshotV1


@dataclass(frozen=True, slots=True, repr=False)
class _JournalAttempt:
    intent: MutationJournalV1
    previous: MutationJournalV1 | None = None
    claim_owner: _AdmittedOwner | None = None


class _Decision(Enum):
    CONFIRM = "confirm"
    CANCEL = "cancel"


class _Refusal(Exception):
    def __init__(self, status: MemoryManagementStatus) -> None:
        self.status = status


_Status = MemoryManagementStatus
_Operation = MemoryManagementOperation
_StoreStatus = WindowsSnapshotStoreStatus
_DRAFT_OPERATIONS = {
    MemorySaveConsentDraftV1: _Operation.SAVE,
    MemoryCorrectConsentDraftV1: _Operation.CORRECT,
    MemoryRemoveConsentDraftV1: _Operation.REMOVE,
    MemoryClearConsentDraftV1: _Operation.CLEAR,
}
_DEFINITE_WRITE_FAILURES = {
    _StoreStatus.BUSY: _Status.BUSY,
    _StoreStatus.CONFLICT: _Status.STALE,
    _StoreStatus.MISSING: _Status.STALE,
    _StoreStatus.CORRUPT: _Status.REFUSED,
    _StoreStatus.REFUSED: _Status.REFUSED,
    _StoreStatus.UNSUPPORTED_PLATFORM: _Status.REFUSED,
}


def _copy_draft(draft: MemoryConsentDraftV1) -> MemoryConsentDraftV1:
    if not any(type(draft) is draft_type for draft_type in _DRAFT_OPERATIONS):
        raise _Refusal(_Status.REFUSED)
    if type(draft) is MemorySaveConsentDraftV1:
        if type(draft.candidate) is not MemoryDraftV1:
            raise _Refusal(_Status.REFUSED)
        return replace(draft, candidate=replace(draft.candidate))
    return replace(draft)


def _copy_snapshot(snapshot: MemoryStorageSnapshotV1) -> MemoryStorageSnapshotV1:
    return MemoryStorageSnapshotV1(snapshot.owner_namespace,
                                   tuple(replace(record) for record in snapshot.records))


def _matches_target(current: _Observation, pending: _UncertainWrite) -> bool:
    return (current.revision is not None and current.revision != pending.prior.revision
            and current.snapshot == pending.target)


def _preview(prior: _Observation, draft: MemoryConsentDraftV1) -> _Review:
    affected = ()
    record_id = text = captured = expires = None
    if type(draft) is MemorySaveConsentDraftV1:
        record_id = draft.candidate_id
        text = draft.candidate.text
        captured = draft.candidate.captured_at_utc
        expires = draft.candidate.proposed_expires_at_utc
    elif type(draft) is MemoryClearConsentDraftV1:
        affected = prior.snapshot.records
    else:
        record = _expected_record(prior.snapshot, draft.record_id, draft.expected_revision)
        affected = (record,)
        if type(draft) is MemoryCorrectConsentDraftV1:
            text = draft.text
            expires = record.expires_at_utc
    return _Review(
        _DRAFT_OPERATIONS[type(draft)], prior.owner.namespace, prior.revision,
        tuple(_ReviewedRecord(item.record_id, item.revision, item.text, item.expires_at_utc)
              for item in affected),
        record_id, text, captured, expires,
    )


def _project(prior: _Observation, draft: MemoryConsentDraftV1,
             now_utc: int) -> MemoryStorageSnapshotV1:
    snapshot, owner = prior.snapshot, prior.owner.namespace
    if type(draft) is MemorySaveConsentDraftV1:
        candidate = draft.candidate
        # Bind the unused candidate ID as the initial record ID in this increment.
        record = DurableMemoryRecordV1(
            SCHEMA_VERSION, draft.candidate_id, owner, candidate.text,
            candidate.source, candidate.source_reference, Sensitivity.ORDINARY,
            candidate.captured_at_utc, now_utc, candidate.proposed_expires_at_utc, None, 1,
        )
        return add_memory_record_v1(snapshot, record, owner_namespace=owner)
    if type(draft) is MemoryCorrectConsentDraftV1:
        return correct_memory_record_v1(
            snapshot, draft.record_id, owner_namespace=owner, expected_revision=draft.expected_revision,
            text=draft.text, corrected_at_utc=now_utc,
        )
    if type(draft) is MemoryRemoveConsentDraftV1:
        return remove_memory_record_v1(
            snapshot, draft.record_id, owner_namespace=owner, expected_revision=draft.expected_revision,
        )
    return MemoryStorageSnapshotV1(owner)


class _MemoryManagementOwner:
    """Creator-thread owner with a single pending review and synthetic ports.

    Only tests compose this owner. The public-in-host methods take data and
    opaque handles. The one-shot confirm callback stays inside trusted review.
    A journal-free synthetic owner must not share storage with journaled writers.
    """

    def __init__(self, *, host: _TrustedHost, store: _SnapshotStore,
                 monotonic_ns: Callable[[], int], utc_seconds: Callable[[], int],
                 journal: _MutationJournalPort | None = None) -> None:
        self._thread = current_thread()
        self._host = host
        self._store = store
        self._monotonic_ns = monotonic_ns
        self._utc_seconds = utc_seconds
        self._busy = self._reentered = False
        self._pending: _Session | None = None
        self._uncertain: _UncertainWrite | None = None
        self._journal = journal
        self._journal_attempt: _JournalAttempt | None = None

    def inspect(self) -> MemoryManagementResultV1:
        """Read the bounded local snapshot, including expired records for management."""
        return self._run(self._inspect)

    def prepare(self, draft: MemoryConsentDraftV1, *,
                expected_snapshot_revision: str | None) -> MemoryManagementResultV1:
        """Prepare one exact review. None expects an absent snapshot."""
        return self._run(self._prepare, draft, expected_snapshot_revision)

    def review(self, session: object) -> MemoryManagementResultV1:
        """Consume the handle and enter trusted review for that operation only."""
        return self._run(self._review, session)

    def cancel(self, session: object) -> MemoryManagementResultV1:
        return self._run(self._cancel, session)

    def reconcile(self) -> MemoryManagementResultV1:
        """Compare current data after an uncertain write without taking action.

        The observation does not establish which writer produced that state.
        """
        return self._run(self._reconcile)

    def _run(self, action: Callable[..., MemoryManagementResultV1],
             *args: object) -> MemoryManagementResultV1:
        if current_thread() is not self._thread:
            return MemoryManagementResultV1(_Status.WRONG_THREAD)
        if self._busy:
            self._reentered = True
            return MemoryManagementResultV1(_Status.REENTRANT)
        self._busy = True
        self._reentered = False
        try:
            try:
                result = action(*args)
            except _Refusal as error:
                result = MemoryManagementResultV1(error.status)
            except JournalBusy:
                result = MemoryManagementResultV1(_Status.BUSY)
            except Exception:
                # Port exceptions are intentionally reduced to a status.
                status = (_Status.REFUSED if self._journal_attempt is None
                          else _Status.RECONCILIATION_REQUIRED)
                result = MemoryManagementResultV1(status)
            if self._reentered:
                self._pending = None
                if self._uncertain is None and self._journal_attempt is None:
                    return MemoryManagementResultV1(_Status.REENTRANT)
                return MemoryManagementResultV1(_Status.RECONCILIATION_REQUIRED)
            return result
        finally:
            self._busy = False

    def _admit(self, operation: MemoryManagementOperation,
               expected: _AdmittedOwner | None = None) -> _AdmittedOwner:
        return self._check_admission(self._host.admitted_owner(operation), expected)

    def _check_admission(self, owner: object,
                         expected: _AdmittedOwner | None) -> _AdmittedOwner:
        if self._reentered:
            raise _Refusal(_Status.REENTRANT)
        if type(owner) is not _AdmittedOwner or type(owner.tenure) is not object:
            raise _Refusal(_Status.REFUSED)
        _identifier(owner.namespace)
        if expected is not None and owner != expected:
            raise _Refusal(_Status.OWNER_CHANGED)
        return _AdmittedOwner(owner.namespace, owner.tenure)

    def _observe(self, operation: MemoryManagementOperation,
                 expected: _AdmittedOwner | None = None) -> _Observation:
        return self._load_admitted(operation, self._admit(operation, expected))

    def _load_admitted(self, operation: MemoryManagementOperation,
                       owner: _AdmittedOwner) -> _Observation:
        return self._load(owner, lambda: self._admit(operation, owner))

    def _load(self, owner: _AdmittedOwner, recheck: Callable[[], _AdmittedOwner]) -> _Observation:
        loaded = self._store.load()
        recheck()
        if type(loaded) is not WindowsSnapshotLoadResultV1:
            raise _Refusal(_Status.REFUSED)
        if loaded.status is _StoreStatus.BUSY:
            raise _Refusal(_Status.BUSY)
        if (loaded.status is _StoreStatus.MISSING and loaded.snapshot is None
                and loaded.revision is None):
            return _Observation(owner, MemoryStorageSnapshotV1(owner.namespace), None)
        if (loaded.status is not _StoreStatus.OK or type(loaded.revision) is not str
                or not _REVISION.fullmatch(loaded.revision)):
            raise _Refusal(_Status.REFUSED)
        validated = _validated_snapshot(loaded.snapshot, owner.namespace)
        return _Observation(owner, _copy_snapshot(validated), loaded.revision)

    def _inspect(self) -> MemoryManagementResultV1:
        current = self._observe(_Operation.INSPECT)
        return MemoryManagementResultV1(_Status.INSPECTED, current.snapshot, current.revision)

    def _now(self) -> int:
        now = self._monotonic_ns()
        if type(now) is not int or now < 0:
            raise _Refusal(_Status.REFUSED)
        return now

    def _fresh(self, session: _Session) -> bool:
        return 0 <= self._now() - session.started_ns < _REVIEW_NS

    def _utc(self) -> int:
        now = self._utc_seconds()
        _time(now)
        return now

    def _prepare(self, draft: MemoryConsentDraftV1,
                 expected_revision: str | None) -> MemoryManagementResultV1:
        if self._uncertain is not None or self._journal_attempt is not None:
            raise _Refusal(_Status.RECONCILIATION_REQUIRED)
        started = self._now()
        if self._pending is not None:
            if self._fresh(self._pending):
                raise _Refusal(_Status.BUSY)
            self._pending = None
        if expected_revision is not None and (type(expected_revision) is not str
                or not _REVISION.fullmatch(expected_revision)):
            raise _Refusal(_Status.REFUSED)
        draft = _copy_draft(draft)
        operation = _DRAFT_OPERATIONS[type(draft)]
        owner = self._admit(operation)
        if owner.namespace != draft.owner_namespace:
            raise _Refusal(_Status.OWNER_CHANGED)
        journal_revision = None
        if self._journal is not None:
            with self._journal.guard(owner.namespace) as journal:
                journal_revision = self._idle_journal(journal, owner.namespace).revision
            if journal_revision is None:
                raise _Refusal(_Status.REFUSED)
            self._admit(operation, owner)
        prior = self._load_admitted(operation, owner)
        if prior.revision != expected_revision:
            raise _Refusal(_Status.STALE)
        preview = _preview(prior, draft)
        _project(prior, draft, self._utc())  # Validate feasibility before asking for review.
        session = _Session(object(), started, prior, draft, preview, journal_revision)
        if not self._fresh(session):
            raise _Refusal(_Status.EXPIRED)
        self._pending = session
        return MemoryManagementResultV1(_Status.PREPARED, session=session.handle)

    def _claim(self, handle: object) -> _Session:
        session = self._pending
        if session is None or handle is not session.handle:
            raise _Refusal(_Status.STALE)
        self._pending = None
        return session

    def _cancel(self, handle: object) -> MemoryManagementResultV1:
        self._claim(handle)
        return MemoryManagementResultV1(_Status.CANCELLED)

    def _check(self, session: _Session) -> None:
        if not self._fresh(session):
            raise _Refusal(_Status.EXPIRED)
        current = self._observe(session.preview.operation, session.prior.owner)
        if current != session.prior:
            raise _Refusal(_Status.STALE)
        if not self._fresh(session):
            raise _Refusal(_Status.EXPIRED)

    def _review(self, handle: object) -> MemoryManagementResultV1:
        session = self._claim(handle)
        self._check(session)
        _project(session.prior, session.draft, self._utc())
        self._admit(session.preview.operation, session.prior.owner)
        if not self._fresh(session):
            raise _Refusal(_Status.EXPIRED)
        active = True
        decision: _Decision | None = None

        def select(selected: _Decision) -> None:
            nonlocal decision
            if current_thread() is not self._thread or not active:
                return
            if decision is not None:
                self._reentered = True
                return
            decision = selected

        if self._reentered:
            raise _Refusal(_Status.REENTRANT)
        try:
            self._host.review(session.preview, confirm=lambda: select(_Decision.CONFIRM),
                              cancel=lambda: select(_Decision.CANCEL))
        finally:
            active = False
        if self._reentered:
            raise _Refusal(_Status.REENTRANT)
        if decision is not _Decision.CONFIRM:
            return MemoryManagementResultV1(_Status.CANCELLED)
        self._check(session)
        target = _project(session.prior, session.draft, self._utc())
        self._admit(session.preview.operation, session.prior.owner)
        if not self._fresh(session):
            raise _Refusal(_Status.EXPIRED)
        if self._reentered:
            raise _Refusal(_Status.REENTRANT)
        if target == session.prior.snapshot:
            return MemoryManagementResultV1(_Status.NO_CHANGE)
        if self._journal is not None:
            return MemoryManagementResultV1(self._commit_journaled(self._journal, session, target))
        return self._commit(session, target)

    def _write(self, prior: _Observation, payload: MemoryStorageSnapshotV1) -> _StoreStatus:
        if prior.revision is None:
            return self._store.create(payload)
        return self._store.update(payload, expected_revision=prior.revision)

    def _commit(self, session: _Session, target: MemoryStorageSnapshotV1) -> MemoryManagementResultV1:
        prior = session.prior
        payload = _copy_snapshot(target)
        # Once an adapter is entered, exceptions or unverifiable readback may
        # mean publication occurred. Keep the latch until explicit readback.
        pending = _UncertainWrite(prior, target)
        self._uncertain = pending
        try:
            outcome = self._write(prior, payload)
            if not self._reentered:
                if outcome is _StoreStatus.OK:
                    current = self._observe(session.preview.operation, prior.owner)
                    if _matches_target(current, pending):
                        self._uncertain = None
                        return MemoryManagementResultV1(_Status.APPLIED)
                elif type(outcome) is _StoreStatus and outcome in _DEFINITE_WRITE_FAILURES:
                    self._uncertain = None
                    return MemoryManagementResultV1(_DEFINITE_WRITE_FAILURES[outcome])
        except Exception:
            # Preserve the latch and return a sanitized outcome.
            pass
        return MemoryManagementResultV1(_Status.RECONCILIATION_REQUIRED)

    def _reconcile(self) -> MemoryManagementResultV1:
        if self._journal is not None:
            return MemoryManagementResultV1(self._reconcile_journaled(self._journal))
        pending = self._uncertain
        if pending is None:
            raise _Refusal(_Status.REFUSED)
        current = self._observe(_Operation.INSPECT, pending.prior.owner)
        if current == pending.prior:
            status = _Status.PRIOR_OBSERVED
        elif _matches_target(current, pending):
            status = _Status.TARGET_OBSERVED
        else:
            return MemoryManagementResultV1(_Status.RECONCILIATION_REQUIRED)
        self._uncertain = None
        return MemoryManagementResultV1(status)

    @staticmethod
    def _journal_state(journal: _JournalTurn, namespace: str) -> MutationJournalV1:
        encoded = journal.load()
        if encoded is None:
            raise _Refusal(_Status.REFUSED)
        return decode_mutation_journal_v1(encoded, owner_namespace=namespace)

    def _idle_journal(self, journal: _JournalTurn, namespace: str) -> MutationJournalV1:
        current = self._journal_state(journal, namespace)
        if current.evidence is not None:
            raise _Refusal(_Status.RECONCILIATION_REQUIRED)
        return current

    @staticmethod
    def _publish_journal(journal: _JournalTurn, previous: MutationJournalV1,
                         state: MutationJournalV1) -> JournalRejected | None:
        encoded = encode_mutation_journal_v1(state)
        outcome = journal.publish(encoded, expected_revision=previous.revision)
        if type(outcome) is JournalRejected:
            return outcome
        if (type(outcome) is not JournalDurableAckV1 or type(outcome.encoded_state) is not bytes
                or outcome.encoded_state != encoded):
            raise _Refusal(_Status.RECONCILIATION_REQUIRED)
        return None

    @staticmethod
    def _commitment(journal: _JournalTurn, audit: MutationAuditV1, prior_revision: str | None,
                    snapshot: MemoryStorageSnapshotV1) -> bytes:
        value = journal.commitment(replace(audit), prior_revision=prior_revision,
                                   snapshot=_copy_snapshot(snapshot))
        if not _valid_commitment(value):
            raise _Refusal(_Status.REFUSED)
        return value

    def _compare_journal(self, journal: _JournalTurn, intent: MutationJournalV1,
                         current: _Observation) -> MemoryManagementStatus:
        evidence, audit = intent.evidence, intent.audit
        if evidence is None or audit is None:
            raise _Refusal(_Status.RECONCILIATION_REQUIRED)
        observed = self._commitment(journal, audit, evidence.prior_revision, current.snapshot)
        if current.revision == evidence.prior_revision:
            if hmac.compare_digest(observed, evidence.prior_commitment):
                return _Status.PRIOR_OBSERVED
        elif current.revision is not None and hmac.compare_digest(observed, evidence.target_commitment):
            return _Status.TARGET_OBSERVED
        return _Status.RECONCILIATION_REQUIRED

    def _commit_journaled(self, port: _MutationJournalPort, session: _Session,
                          target: MemoryStorageSnapshotV1) -> MemoryManagementStatus:
        prior, operation = session.prior, session.preview.operation
        status = _Status.RECONCILIATION_REQUIRED
        try:
            with port.guard(prior.owner.namespace) as journal:
                self._admit(operation, prior.owner)
                previous = self._idle_journal(journal, prior.owner.namespace)
                if previous.revision != session.journal_revision:
                    raise _Refusal(_Status.STALE)
                self._check(session)
                audit = MutationAuditV1(uuid4().hex, MutationKind[operation.name], MutationStage.INTENT)
                evidence = MutationEvidenceV1(
                    prior.revision,
                    self._commitment(journal, audit, prior.revision, prior.snapshot),
                    self._commitment(journal, audit, prior.revision, target),
                )
                intent = previous.claim(audit, evidence)
                self._admit(operation, prior.owner)
                if not self._fresh(session):
                    raise _Refusal(_Status.EXPIRED)
                if self._reentered:
                    raise _Refusal(_Status.REENTRANT)
                self._journal_attempt = _JournalAttempt(intent, previous, prior.owner)
                rejection = self._publish_journal(journal, previous, intent)
                if rejection is None:
                    status = self._write_journaled(journal, session, target, intent)
                elif rejection is JournalRejected.CONFLICT:
                    status = _Status.STALE
                else:
                    status = _Status.REFUSED
            if status is not _Status.RECONCILIATION_REQUIRED:
                self._admit(operation, prior.owner)
        except Exception:
            if self._journal_attempt is None:
                raise
            return _Status.RECONCILIATION_REQUIRED
        if not self._reentered and status is not _Status.RECONCILIATION_REQUIRED:
            self._journal_attempt = None
        return status

    def _write_journaled(self, journal: _JournalTurn, session: _Session,
                         target: MemoryStorageSnapshotV1, intent: MutationJournalV1) -> MemoryManagementStatus:
        prior, operation = session.prior, session.preview.operation
        # The claim could have taken time or called out into a trusted adapter.
        # A failed pre-effect check leaves the intent for explicit readback.
        self._check(session)
        _project(prior, session.draft, self._utc())
        self._admit(operation, prior.owner)
        if not self._fresh(session):
            raise _Refusal(_Status.EXPIRED)
        if self._reentered:
            raise _Refusal(_Status.REENTRANT)
        outcome = self._write(prior, _copy_snapshot(target))
        if type(outcome) is not _StoreStatus or (outcome is not _StoreStatus.OK
                                                and outcome not in _DEFINITE_WRITE_FAILURES):
            return _Status.RECONCILIATION_REQUIRED
        current = self._observe(operation, prior.owner)
        observed = self._compare_journal(journal, intent, current)
        if outcome is _StoreStatus.OK and observed is _Status.TARGET_OBSERVED:
            stage, status = MutationStage.APPLIED, _Status.APPLIED
        elif outcome in _DEFINITE_WRITE_FAILURES and observed is _Status.PRIOR_OBSERVED:
            stage, status = MutationStage.WRITE_REJECTED, _DEFINITE_WRITE_FAILURES[outcome]
        else:
            return _Status.RECONCILIATION_REQUIRED
        self._admit(operation, prior.owner)
        if self._publish_journal(journal, intent, intent.finish(stage)) is not None:
            return _Status.RECONCILIATION_REQUIRED
        self._admit(operation, prior.owner)
        return status

    def _reconcile_journaled(self, port: _MutationJournalPort) -> MemoryManagementStatus:
        owner = self._admit(_Operation.INSPECT)
        attempt = self._journal_attempt
        if attempt is not None and attempt.intent.owner_namespace != owner.namespace:
            raise _Refusal(_Status.OWNER_CHANGED)
        observed, resolved = _Status.RECONCILIATION_REQUIRED, False
        with port.guard(owner.namespace) as journal:
            self._admit(_Operation.INSPECT, owner)
            state = self._journal_state(journal, owner.namespace)
            if attempt is None:
                if state.evidence is None:
                    raise _Refusal(_Status.REFUSED)
                attempt = _JournalAttempt(state)
            intent = attempt.intent
            audit = intent.audit
            if audit is None:
                return _Status.RECONCILIATION_REQUIRED
            if state == attempt.previous:
                if owner != attempt.claim_owner:
                    raise _Refusal(_Status.OWNER_CHANGED)
            elif state != intent and (state.revision != intent.revision + 1 or state.audit is None
                                      or state != intent.finish(state.audit.stage)):
                return _Status.RECONCILIATION_REQUIRED

            def readback_admission() -> _AdmittedOwner:
                host = cast(_JournalHost, self._host)
                admitted = host.admitted_reconciliation_owner(_Operation[audit.operation.name],
                                                               operation_id=audit.operation_id)
                return self._check_admission(admitted, owner)

            readback_admission()
            current = self._load(owner, readback_admission)
            observed = self._compare_journal(journal, intent, current)
            resolved = self._close_reconciliation(journal, state, attempt, observed, readback_admission)
        if not resolved or self._reentered:
            return _Status.RECONCILIATION_REQUIRED
        readback_admission()
        self._journal_attempt = None
        return observed

    def _close_reconciliation(self, journal: _JournalTurn, state: MutationJournalV1,
                              attempt: _JournalAttempt, observed: MemoryManagementStatus,
                              recheck: Callable[[], _AdmittedOwner]) -> bool:
        intent = attempt.intent
        if observed is _Status.RECONCILIATION_REQUIRED:
            return False
        recheck()
        if observed is _Status.PRIOR_OBSERVED:
            if state == attempt.previous:
                # A lost claim acknowledgement with no recorded claim or effect.
                return True
            stage, completed = MutationStage.PRIOR_OBSERVED, MutationStage.WRITE_REJECTED
        else:
            stage, completed = MutationStage.TARGET_OBSERVED, MutationStage.APPLIED
        terminal = intent.finish(stage)
        if state in (terminal, intent.finish(completed)):
            # Terminal publication succeeded even though its acknowledgement was lost.
            return True
        if state != intent:
            return False
        self._journal_attempt = attempt
        if self._publish_journal(journal, intent, terminal) is not None:
            return False
        recheck()
        return True
