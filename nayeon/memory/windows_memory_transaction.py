"""Composition of the Windows Memory journal and snapshot ports.

The management owner retains admission, review and reconciliation decisions.
This adapter binds both ports to one account, profile and synchronous turn.
The release candidate acknowledges authenticated, independently reopened
journal publication. Its terminal acknowledgement covers the snapshot ordering
of participating writers during process termination while Windows/NTFS run.
The ordinary constructor still uses the inert journal port.
"""
from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
import hmac
from threading import current_thread

from . import windows_mutation_journal as _journal
from . import windows_snapshot_store as _fs
from .contracts import MemoryContractError
from .mutation_journal import (
    JournalDurableAckV1,
    JournalRejected,
    MutationStage,
    decode_mutation_journal_v1,
)
from .storage_snapshot import MemoryStorageSnapshotV1


_Status = _fs.WindowsSnapshotStoreStatus
_Refused = _journal._CustodyRefused


class _BoundNative:
    """Keep even the lower-level operations' identity captures on this binding."""

    def __init__(self, native):
        if type(native) in (_fs._WindowsNative, _journal._ProductionNative):
            raise _Refused()  # Never adapt the live LocalAppData endpoint.
        self._native = native
        self._identity = native.identity()
        self._folder = native.known_folder()

    def identity(self):
        _fs._same_identity(self._native, self._identity)
        return self._identity

    def known_folder(self):
        if self._native.known_folder() != self._folder:
            raise _fs._Refused()
        return self._folder

    def __getattr__(self, name):
        return getattr(self._native, name)


class _WindowsMemoryTransaction:
    """Use the same instance as both private management-owner ports."""

    def __init__(self, native):
        self._bind(_BoundNative(native))

    @classmethod
    def _for_isolated_candidate(cls, native):
        if type(native) is not _journal._IsolatedNative:
            raise _Refused()
        try:
            native.identity()
        except _journal._ERRORS:
            raise _Refused() from None
        port = cls.__new__(cls)
        port._bind(native)
        return port

    @classmethod
    def _for_production_candidate(cls, hwnd, *, require_current):
        native = _journal._ProductionNative(hwnd, require_current=require_current)
        port = cls.__new__(cls)
        port._bind(native)
        return port

    def _probe_setup(self, owner_namespace):
        self._check_thread()
        if self._guarding:
            raise _Refused()
        return _journal._probe_provisioning(self._native, owner_namespace)

    def _provision_setup(self, owner_namespace, target):
        self._check_thread()
        if self._guarding or type(target) is not _journal._ProvisioningTarget:
            raise _Refused()
        self._guarding = True
        try:
            with _journal._admit_create_only_provisioning(
                self._native, owner_namespace, target=target,
            ) as admission:
                _journal._provision(self._native, owner_namespace, admission=admission)
            if _journal._probe_provisioning(self._native, owner_namespace) is not None:
                raise _Refused()
        finally:
            self._guarding = False

    def _bind(self, native):
        self._native = native
        self._thread = current_thread()
        self._guarding = False
        self._turn = None

    def _check_thread(self):
        if current_thread() is not self._thread:
            raise _Refused()

    def guard(self, owner_namespace, *, readback_only=False):
        return _TransactionGuard(self, owner_namespace, readback_only)

    @contextmanager
    def _hold(self, owner_namespace, readback_only):
        self._check_thread()
        if self._guarding:
            raise _Refused()
        self._guarding = True
        try:
            with _journal._Guard(self._native, owner_namespace) as journal:
                turn = _TransactionTurn(self, journal, owner_namespace, readback_only)
                self._turn = turn
                try:
                    yield turn
                finally:
                    self._turn = None
                    turn._clear()
        finally:
            self._guarding = False

    def load(self):
        self._check_thread()
        if self._turn is not None:
            return self._turn._read_snapshot()
        if self._guarding or type(self._native) is _journal._ProductionNative:
            raise _Refused()
        return _fs._operate(self._native)

    def create(self, snapshot):
        self._check_thread()
        if self._turn is None:
            return _Status.REFUSED
        return self._turn._write_snapshot(snapshot, None)

    def update(self, snapshot, *, expected_revision):
        self._check_thread()
        if self._turn is None or type(expected_revision) is not str:
            return _Status.REFUSED
        return self._turn._write_snapshot(snapshot, expected_revision)


class _TransactionGuard(AbstractContextManager):
    def __init__(self, port, namespace, readback_only):
        self._port = port
        self._context = port._hold(namespace, readback_only)
        self._turn = None

    def __enter__(self):
        self._port._check_thread()
        if self._context is None or self._turn is not None:
            raise _Refused()
        try:
            self._turn = self._context.__enter__()
        except BaseException:
            self._context = None
            raise
        return self._turn

    def __exit__(self, *exc):
        self._port._check_thread()
        if self._turn is None or self._port._turn is not self._turn or self._turn._working:
            raise _Refused()
        try:
            return self._context.__exit__(*exc)
        finally:
            self._turn = self._context = None


class _TransactionTurn:
    def __init__(self, port, journal, namespace, readback_only):
        self._port, self._journal, self._namespace = port, journal, namespace
        self._readback_only = readback_only
        self._working = False
        self._claim_entered = self._terminal_entered = self._write_entered = False
        self._intent = self._write_status = self._observation = None

    def _clear(self):
        self._intent = self._observation = None

    @contextmanager
    def _use(self):
        self._port._check_thread()
        if self._port._turn is not self or self._working:
            raise _Refused()
        self._working = True
        try:
            yield
        finally:
            self._working = False

    def load(self):
        with self._use():
            return self._journal.load()

    def commitment(self, audit, *, prior_revision, snapshot):
        with self._use():
            return self._journal.commitment(audit, prior_revision=prior_revision, snapshot=snapshot)

    def _state(self, encoded):
        return decode_mutation_journal_v1(encoded, owner_namespace=self._namespace)

    def publish(self, encoded_state, *, expected_revision):
        with self._use():
            if self._terminal_entered or type(expected_revision) is not int:
                return JournalRejected.REFUSED
            current = self._state(self._journal.load())
            if current.revision != expected_revision:
                return JournalRejected.CONFLICT
            try:
                proposed = self._state(encoded_state)
            except MemoryContractError:
                return JournalRejected.REFUSED
            if not _journal._legal_successor(current, proposed):
                return JournalRejected.REFUSED
            candidate = _journal._candidate_native(self._port._native)
            if proposed.evidence is not None:
                if self._readback_only or self._claim_entered:
                    return JournalRejected.REFUSED
                self._claim_entered = True
                self._observation = None
            else:
                if proposed.audit.stage is not self._terminal_stage(current):
                    return JournalRejected.REFUSED
                if candidate and not self._verify_snapshot(current, proposed.audit.stage):
                    return JournalRejected.REFUSED
                self._terminal_entered = True

            if candidate:
                rejection = self._journal._publish_verified(encoded_state, expected_revision=expected_revision)
                if rejection is not None:
                    return rejection
                outcome = JournalDurableAckV1(encoded_state)
            else:
                outcome = self._journal.publish(encoded_state, expected_revision=expected_revision)
                if type(outcome) is JournalRejected:
                    return outcome
                if (type(outcome) is not JournalDurableAckV1 or type(outcome.encoded_state) is not bytes
                        or outcome.encoded_state != encoded_state or self._journal.load() != encoded_state):
                    raise _Refused()  # Publication may have occurred. Fresh readback is required.
            if proposed.evidence is not None:
                self._intent = proposed
            return outcome

    def _read_snapshot(self):
        with self._use(), self._journal._use():
            self._observation = None
            result = _fs._operate(self._port._native)
        self._observation = result
        return result

    def _verify_snapshot(self, intent, stage):
        # Hold the same journal guard through a separate synchronous snapshot
        # load and terminal publication. An ambiguous effect stays pending.
        observed, self._observation = self._observation, None
        with self._journal._use():
            readback = _fs._operate(self._port._native)
        if (observed is None or type(readback) is not _fs.WindowsSnapshotLoadResultV1 or readback != observed
                or readback.revision != observed.revision):
            return False
        self._observation = readback
        return self._terminal_stage(intent) is stage

    def _observed_stage(self, intent):
        observed, evidence = self._observation, intent.evidence
        if type(observed) is not _fs.WindowsSnapshotLoadResultV1:
            return None
        if (observed.status is _Status.MISSING and observed.revision is None
                and observed.snapshot is None):
            snapshot = MemoryStorageSnapshotV1(self._namespace)
        elif (observed.status is _Status.OK and type(observed.revision) is str
              and type(observed.snapshot) is MemoryStorageSnapshotV1
              and observed.snapshot.owner_namespace == self._namespace):
            snapshot = observed.snapshot
        else:
            return None
        digest = self._journal.commitment(intent.audit, prior_revision=evidence.prior_revision,
                                          snapshot=snapshot)
        if observed.revision == evidence.prior_revision:
            if hmac.compare_digest(digest, evidence.prior_commitment):
                return MutationStage.PRIOR_OBSERVED
        elif observed.revision is not None and hmac.compare_digest(digest, evidence.target_commitment):
            return MutationStage.TARGET_OBSERVED
        return None

    def _write_snapshot(self, snapshot, expected_revision):
        with self._use():
            intent = self._intent
            if self._write_entered or self._terminal_entered or intent is None:
                return _Status.REFUSED
            self._write_entered = True
            evidence = intent.evidence
            if expected_revision != evidence.prior_revision:
                return _Status.CONFLICT
            if self._state(self._journal.load()) != intent:
                raise _Refused()
            if self._observed_stage(intent) is not MutationStage.PRIOR_OBSERVED:
                return _Status.CONFLICT
            digest = self._journal.commitment(intent.audit, prior_revision=expected_revision,
                                              snapshot=snapshot)
            if not hmac.compare_digest(digest, evidence.target_commitment):
                return _Status.REFUSED
            self._observation = None
            with self._journal._use():
                if expected_revision is None:
                    result = _fs._operate(self._port._native, snapshot, create=True)
                else:
                    result = _fs._operate(self._port._native, snapshot, update=True,
                                          expected_revision=expected_revision)
            self._write_status = result.status
            return result.status

    def _terminal_stage(self, current):
        observed = self._observed_stage(current)
        if not self._claim_entered:
            return observed  # Fresh turn: only snapshot readback can resolve an intent.
        if current != self._intent:
            return None
        if self._write_status is _Status.OK and observed is MutationStage.TARGET_OBSERVED:
            return MutationStage.APPLIED
        if (self._write_status in (_Status.BUSY, _Status.CONFLICT, _Status.MISSING,
                                   _Status.CORRUPT, _Status.REFUSED, _Status.UNSUPPORTED_PLATFORM)
                and observed is MutationStage.PRIOR_OBSERVED):
            return MutationStage.WRITE_REJECTED
        return None
