"""Synthetic Memory ownership and publication tests. No native or Tk adapters."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from threading import Thread
import unittest

from nayeon.memory.consent_draft import (
    MemoryClearConsentDraftV1,
    MemoryCorrectConsentDraftV1,
    MemoryRemoveConsentDraftV1,
    MemorySaveConsentDraftV1,
)
from nayeon.memory.contracts import MemoryDraftV1, SourceKind
from nayeon.memory.management_owner import (
    MemoryManagementOperation as Operation,
    MemoryManagementStatus as Status,
    _AdmittedOwner,
    _MemoryManagementOwner,
)
from nayeon.memory.mutation_journal import (
    JournalBusy,
    JournalDurableAckV1,
    JournalRejected,
    MutationJournalV1,
    MutationStage as Stage,
    decode_mutation_journal_v1,
    encode_mutation_journal_v1,
    snapshot_commitment_v1,
)
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1
from nayeon.memory.windows_snapshot_store import (
    WindowsSnapshotLoadResultV1,
    WindowsSnapshotStoreStatus as StoreStatus,
)


_OWNER = "a" * 32
_OTHER = "b" * 32
_RECORD = "c" * 32
_SECOND = "d" * 32
_TEXT = "Synthetic planetarium preference"
_CORRECTION = "Synthetic observatory preference"
_DEADLINE = 30_000_000_000


def _save(record_id=_RECORD):
    return MemorySaveConsentDraftV1(
        owner_namespace=_OWNER, candidate_id=record_id,
        candidate=MemoryDraftV1(_OWNER, _TEXT, SourceKind.EXPLICIT_USER, "human-save", 90, 120),
    )


def _correct(revision=1):
    return MemoryCorrectConsentDraftV1(owner_namespace=_OWNER, record_id=_RECORD,
                                      expected_revision=revision, text=_CORRECTION)


def _remove(revision=1):
    return MemoryRemoveConsentDraftV1(owner_namespace=_OWNER, record_id=_RECORD,
                                     expected_revision=revision)


def _clear():
    return MemoryClearConsentDraftV1(owner_namespace=_OWNER)


class _Host:
    def __init__(self):
        self.identity = _AdmittedOwner(_OWNER, object())
        self.denied = set()
        self.admissions = []
        self.reviews = []
        self.decide = self.select_confirm

    def admitted_owner(self, operation):
        self.admissions.append(operation)
        return None if operation in self.denied else self.identity

    def review(self, preview, *, confirm, cancel):
        self.reviews.append(preview)
        return self.decide(preview, confirm, cancel)

    @staticmethod
    def select_confirm(_preview, confirm, _cancel):
        # Synthetic event selection. It is never evidence of human consent.
        confirm()


class _Store:
    def __init__(self):
        self.snapshot = None
        self.generation = 0
        self.loads = 0
        self.writes = []
        self.load_hook = None
        self.write_hook = None

    @property
    def revision(self):
        return f"{self.generation:064x}" if self.snapshot is not None else None

    def load(self):
        self.loads += 1
        if self.load_hook is not None:
            outcome = self.load_hook()
            if outcome is not None:
                return outcome
        if self.snapshot is None:
            return WindowsSnapshotLoadResultV1(StoreStatus.MISSING)
        return WindowsSnapshotLoadResultV1(StoreStatus.OK, self.snapshot, self.revision)

    def publish(self, snapshot):
        self.snapshot = snapshot
        self.generation += 1

    def _write(self, operation, snapshot, expected_revision):
        self.writes.append((operation, expected_revision, snapshot))
        if self.write_hook is not None:
            outcome = self.write_hook(snapshot)
            if outcome is not None:
                return outcome
        if self.revision != expected_revision:
            return StoreStatus.CONFLICT
        self.publish(snapshot)
        return StoreStatus.OK

    def create(self, snapshot):
        return self._write("create", snapshot, None)

    def update(self, snapshot, *, expected_revision):
        return self._write("update", snapshot, expected_revision)


class MemoryManagementOwnerTests(unittest.TestCase):
    def setUp(self):
        self.host = _Host()
        self.store = _Store()
        self.ns = 10
        self.utc = 100
        self.owner = self.make_owner()

    def make_owner(self):
        return _MemoryManagementOwner(host=self.host, store=self.store,
                                      monotonic_ns=lambda: self.ns, utc_seconds=lambda: self.utc)

    def prepare(self, draft):
        result = self.owner.prepare(draft, expected_snapshot_revision=self.store.revision)
        self.assertIs(result.status, Status.PREPARED)
        self.assertIs(type(result.session), object)
        return result.session

    def apply(self, draft):
        result = self.owner.review(self.prepare(draft))
        self.assertIs(result.status, Status.APPLIED)
        self.assertIsNone(result.snapshot)
        self.assertIsNone(result.snapshot_revision)
        self.assertIsNone(result.session)

    def test_save_requires_review_and_inspects_exact_readback(self):
        missing = self.owner.inspect()
        self.assertIs(missing.status, Status.INSPECTED)
        self.assertEqual(missing.snapshot, MemoryStorageSnapshotV1(_OWNER))
        self.assertIsNone(missing.snapshot_revision)
        self.assertFalse(self.store.writes)

        draft = _save()
        session = self.prepare(draft)
        self.assertFalse(self.host.reviews)
        self.assertFalse(self.store.writes)
        # Even a bypass of the caller-owned frozen slots cannot change the review.
        object.__setattr__(draft.candidate, "text", "Changed synthetic text")
        object.__setattr__(draft, "candidate_id", _SECOND)
        self.utc = 105
        self.assertIs(self.owner.review(session).status, Status.APPLIED)

        preview, = self.host.reviews
        self.assertIs(preview.operation, Operation.SAVE)
        self.assertEqual((preview.owner_namespace, preview.snapshot_revision), (_OWNER, None))
        self.assertEqual((preview.proposed_record_id, preview.proposed_text), (_RECORD, _TEXT))
        self.assertEqual((preview.captured_at_utc, preview.expires_at_utc), (90, 120))
        self.assertEqual(preview.affected_records, ())
        self.assertNotIn(_TEXT, repr(preview))
        inspected = self.owner.inspect()
        record, = inspected.snapshot.records
        self.assertEqual((record.record_id, record.text, record.revision), (_RECORD, _TEXT, 1))
        self.assertEqual((record.confirmed_at_utc, record.expires_at_utc), (105, 120))
        self.assertEqual(inspected.snapshot_revision, self.store.revision)
        self.assertNotIn(inspected.snapshot_revision, repr(inspected))
        self.assertNotIn(_TEXT, repr(inspected))
        self.assertEqual(self.store.writes[0][:2], ("create", None))
        object.__setattr__(record, "text", "Changed synthetic inspection")
        self.assertEqual(self.store.snapshot.records[0].text, _TEXT)

    def test_correct_preserves_retention_and_binds_both_revisions(self):
        self.apply(_save())
        before = self.store.snapshot.records[0]
        expected = self.store.revision
        self.utc = 110
        self.apply(_correct())
        current, = self.store.snapshot.records
        self.assertEqual(current, replace(before, text=_CORRECTION, revision=2, corrected_at_utc=110))
        preview = self.host.reviews[-1]
        self.assertIs(preview.operation, Operation.CORRECT)
        self.assertEqual(preview.snapshot_revision, expected)
        self.assertEqual((preview.proposed_text, preview.expires_at_utc), (_CORRECTION, 120))
        self.assertEqual(tuple(preview.affected_records[0]), (_RECORD, 1, _TEXT, 120))
        self.assertNotIn(_TEXT, repr(preview.affected_records))
        self.assertEqual(self.store.writes[-1][:2], ("update", expected))
        for stale in (_correct(), _remove()):
            self.assertIs(self.owner.prepare(stale, expected_snapshot_revision=self.store.revision).status,
                          Status.REFUSED)
        self.assertEqual(len(self.store.writes), 2)

    def test_remove_can_review_and_logically_remove_expired_records(self):
        self.apply(_save())
        self.utc = 120
        self.assertEqual(self.owner.inspect().snapshot.records[0].record_id, _RECORD)
        self.apply(_remove())
        preview = self.host.reviews[-1]
        self.assertIs(preview.operation, Operation.REMOVE)
        self.assertEqual(tuple(preview.affected_records[0]), (_RECORD, 1, _TEXT, 120))
        self.assertEqual(self.store.snapshot.records, ())
        self.assertIsNotNone(self.store.revision)

    def test_clear_reviews_whole_owner_snapshot_and_empty_clear_is_noop(self):
        self.assertIs(self.owner.review(self.prepare(_clear())).status, Status.NO_CHANGE)
        self.assertFalse(self.store.writes)
        self.apply(_save(_SECOND))
        self.apply(_save())
        prior = self.store.revision
        self.apply(_clear())
        preview = self.host.reviews[-1]
        self.assertIs(preview.operation, Operation.CLEAR)
        self.assertEqual(preview.owner_namespace, _OWNER)
        self.assertEqual(preview.snapshot_revision, prior)
        self.assertEqual(tuple(record.record_id for record in preview.affected_records), (_RECORD, _SECOND))
        self.assertEqual(self.owner.inspect().snapshot.records, ())

    def test_cancel_before_or_during_review_never_enters_write(self):
        session = self.prepare(_save())
        self.assertIs(self.owner.cancel(session).status, Status.CANCELLED)
        self.assertIs(self.owner.review(session).status, Status.STALE)
        self.assertFalse(self.host.reviews)
        self.host.decide = lambda _preview, _confirm, cancel: cancel()
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.CANCELLED)
        self.assertFalse(self.store.writes)

    def test_return_values_and_callback_after_review_supply_no_selection(self):
        retained = []

        for value in (True, "confirm", _save()):
            def decide(_preview, confirm, _cancel):
                retained.append(confirm)
                return value

            self.host.decide = decide
            self.assertIs(self.owner.review(self.prepare(_save())).status, Status.CANCELLED)
            retained[-1]()

        self.assertIs(self.owner.review(True).status, Status.STALE)
        self.assertIs(self.owner.review(_save()).status, Status.STALE)
        self.assertFalse(self.store.writes)

    def test_deadline_is_exclusive_before_review_and_before_publish(self):
        session = self.prepare(_save())
        self.ns += _DEADLINE
        self.assertIs(self.owner.review(session).status, Status.EXPIRED)
        self.assertFalse(self.host.reviews)

        def decide(_preview, confirm, _cancel):
            confirm()
            self.ns += _DEADLINE

        self.host.decide = decide
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.EXPIRED)
        self.assertFalse(self.store.writes)

    def test_clock_rollback_and_record_expiry_refuse_publication(self):
        session = self.prepare(_save())
        self.ns -= 1
        self.assertIs(self.owner.review(session).status, Status.EXPIRED)

        def decide(_preview, confirm, _cancel):
            self.utc = 120
            confirm()

        self.host.decide = decide
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.REFUSED)
        self.assertFalse(self.store.writes)

    def test_stale_revision_before_prepare_before_review_and_after_selection(self):
        self.apply(_save())
        self.assertIs(self.owner.prepare(_remove(), expected_snapshot_revision=None).status, Status.STALE)
        session = self.prepare(_remove())
        self.store.publish(self.store.snapshot)
        self.assertIs(self.owner.review(session).status, Status.STALE)
        self.assertEqual(len(self.host.reviews), 1)

        def decide(_preview, confirm, _cancel):
            confirm()
            self.store.publish(self.store.snapshot)

        self.host.decide = decide
        self.assertIs(self.owner.review(self.prepare(_remove())).status, Status.STALE)
        self.assertEqual(len(self.store.writes), 1)

    def test_same_revision_with_changed_data_is_stale(self):
        self.apply(_save())
        session = self.prepare(_remove())
        self.store.snapshot = MemoryStorageSnapshotV1(_OWNER)
        self.assertIs(self.owner.review(session).status, Status.STALE)
        self.assertEqual(len(self.store.writes), 1)

    def test_owner_change_and_new_tenure_deny_stale_handle(self):
        for namespace in (_OTHER, _OWNER):
            with self.subTest(namespace=namespace):
                self.host.identity = _AdmittedOwner(_OWNER, object())
                session = self.prepare(_save())
                self.host.identity = _AdmittedOwner(namespace, object())
                self.assertIs(self.owner.review(session).status, Status.OWNER_CHANGED)
        self.assertFalse(self.host.reviews)
        self.assertFalse(self.store.writes)

    def test_owner_changes_during_load_or_review_fail_closed(self):
        def change_owner():
            self.host.identity = _AdmittedOwner(_OTHER, object())

        self.store.load_hook = change_owner
        result = self.owner.inspect()
        self.assertIs(result.status, Status.OWNER_CHANGED)
        self.assertIsNone(result.snapshot)
        self.store.load_hook = None
        self.host.identity = _AdmittedOwner(_OWNER, object())

        def decide(_preview, confirm, _cancel):
            change_owner()
            confirm()

        self.host.decide = decide
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.OWNER_CHANGED)
        self.assertFalse(self.store.writes)

    def test_local_admission_is_checked_before_reads_and_again_before_write(self):
        self.host.denied.add(Operation.INSPECT)
        self.assertIs(self.owner.inspect().status, Status.REFUSED)
        self.assertEqual(self.store.loads, 0)

        def decide(_preview, confirm, _cancel):
            self.host.denied.add(Operation.SAVE)
            confirm()

        self.host.decide = decide
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.REFUSED)
        self.assertFalse(self.store.writes)

    def test_foreign_draft_is_refused_before_the_store_is_entered(self):
        draft = MemoryClearConsentDraftV1(owner_namespace=_OTHER)
        self.assertIs(self.owner.prepare(draft, expected_snapshot_revision=None).status,
                      Status.OWNER_CHANGED)
        self.assertEqual(self.store.loads, 0)
        self.assertFalse(self.host.reviews)
        self.assertFalse(self.store.writes)

    def test_operation_and_owner_instance_mismatch_and_replay(self):
        self.apply(_save())
        remove = self.prepare(_remove())
        self.assertIs(self.owner.cancel(remove).status, Status.CANCELLED)
        clear = self.prepare(_clear())
        self.assertIs(self.owner.review(remove).status, Status.STALE)
        self.assertIs(self.make_owner().review(clear).status, Status.STALE)
        self.assertIs(self.owner.review(clear).status, Status.APPLIED)
        self.assertIs(self.owner.review(clear).status, Status.STALE)
        self.assertIs(self.owner.cancel(clear).status, Status.STALE)
        self.assertEqual([preview.operation for preview in self.host.reviews],
                         [Operation.SAVE, Operation.CLEAR])
        self.assertEqual(len(self.store.writes), 2)

    def test_previous_operation_callback_cannot_confirm_later_operation(self):
        retained = []
        self.host.decide = lambda _preview, confirm, _cancel: retained.append(confirm)
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.CANCELLED)
        self.host.decide = _Host.select_confirm
        self.apply(_save())
        self.host.decide = lambda _preview, _confirm, _cancel: retained[0]()
        self.assertIs(self.owner.review(self.prepare(_clear())).status, Status.CANCELLED)
        self.assertEqual(len(self.store.writes), 1)

    def test_pending_review_is_exclusive_and_expired_one_can_be_replaced(self):
        old = self.prepare(_save())
        self.assertIs(self.owner.prepare(_clear(), expected_snapshot_revision=None).status, Status.BUSY)
        self.ns += _DEADLINE
        new = self.prepare(_clear())
        self.assertIs(self.owner.review(old).status, Status.STALE)
        self.assertIs(self.owner.review(new).status, Status.NO_CHANGE)
        self.assertFalse(self.store.writes)

    def test_busy_on_load_or_publication_consumes_no_additional_authority(self):
        session = self.prepare(_save())
        self.store.load_hook = lambda: WindowsSnapshotLoadResultV1(StoreStatus.BUSY)
        self.assertIs(self.owner.review(session).status, Status.BUSY)
        self.assertFalse(self.store.writes)
        self.assertFalse(self.host.reviews)
        self.store.load_hook = None
        self.store.write_hook = lambda _snapshot: StoreStatus.BUSY
        session = self.prepare(_save())
        self.assertIs(self.owner.review(session).status, Status.BUSY)
        self.assertIsNone(self.store.snapshot)
        self.assertIs(self.owner.review(session).status, Status.STALE)
        self.assertEqual(len(self.store.writes), 1)
        self.assertIs(self.owner.reconcile().status, Status.REFUSED)

    def test_compare_and_swap_conflict_preserves_competing_snapshot(self):
        self.apply(_save())
        previous = self.store.snapshot
        self.store.write_hook = lambda _snapshot: self.store.publish(previous)
        self.assertIs(self.owner.review(self.prepare(_remove())).status, Status.STALE)
        self.assertEqual(self.store.snapshot, previous)
        self.assertEqual(len(self.store.writes), 2)

    def test_ambiguous_write_requires_explicit_readback_without_retry(self):
        def uncertain(snapshot):
            self.store.publish(snapshot)
            return StoreStatus.UNVERIFIED

        self.store.write_hook = uncertain
        session = self.prepare(_save())
        self.assertIs(self.owner.review(session).status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.owner.review(session).status, Status.STALE)
        self.assertIs(self.owner.inspect().status, Status.INSPECTED)
        self.assertIs(self.owner.prepare(_clear(), expected_snapshot_revision=self.store.revision).status,
                      Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.owner.reconcile().status, Status.TARGET_OBSERVED)
        self.assertEqual(len(self.store.writes), 1)
        self.store.write_hook = None
        self.apply(_clear())

    def test_ambiguous_without_publication_observes_prior_and_never_retries(self):
        self.apply(_save())
        self.store.write_hook = lambda _snapshot: StoreStatus.UNVERIFIED
        self.assertIs(self.owner.review(self.prepare(_remove())).status, Status.RECONCILIATION_REQUIRED)
        self.store.load_hook = lambda: WindowsSnapshotLoadResultV1(StoreStatus.BUSY)
        self.assertIs(self.owner.reconcile().status, Status.BUSY)
        self.store.load_hook = None
        self.assertIs(self.owner.reconcile().status, Status.PRIOR_OBSERVED)
        self.assertEqual(len(self.store.writes), 2)

    def test_clear_ok_with_missing_snapshot_is_ambiguous(self):
        self.apply(_save())

        def disappear(_snapshot):
            self.store.snapshot = None
            return StoreStatus.OK

        self.store.write_hook = disappear
        self.assertIs(self.owner.review(self.prepare(_clear())).status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.owner.reconcile().status, Status.RECONCILIATION_REQUIRED)
        self.assertEqual(len(self.store.writes), 2)

    def test_store_ok_without_available_readback_requires_reconciliation(self):
        def unavailable_readback(snapshot):
            self.store.publish(snapshot)
            self.store.load_hook = lambda: WindowsSnapshotLoadResultV1(StoreStatus.BUSY)
            return StoreStatus.OK

        self.store.write_hook = unavailable_readback
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.owner.reconcile().status, Status.BUSY)
        self.store.load_hook = None
        self.assertIs(self.owner.reconcile().status, Status.TARGET_OBSERVED)
        self.assertEqual(len(self.store.writes), 1)

    def test_reconciliation_refuses_changed_tenure_and_divergent_observation(self):
        owner_before = self.host.identity

        def uncertain(_snapshot):
            self.store.publish(MemoryStorageSnapshotV1(_OWNER))
            return StoreStatus.UNVERIFIED

        self.store.write_hook = uncertain
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.RECONCILIATION_REQUIRED)
        self.host.identity = _AdmittedOwner(_OWNER, object())
        self.assertIs(self.owner.reconcile().status, Status.OWNER_CHANGED)
        self.host.identity = owner_before
        self.assertIs(self.owner.reconcile().status, Status.RECONCILIATION_REQUIRED)
        self.assertEqual(len(self.store.writes), 1)

    def test_readback_validates_exact_output_even_if_adapter_mutates_payload(self):
        def wrong_publication(snapshot):
            object.__setattr__(snapshot.records[0], "text", "Different synthetic record")
            self.store.publish(snapshot)
            return StoreStatus.OK

        self.store.write_hook = wrong_publication
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.owner.reconcile().status, Status.RECONCILIATION_REQUIRED)
        self.assertEqual(len(self.store.writes), 1)

    def test_sanitizes_host_and_store_faults_preserving_uncertainty_after_effect(self):
        def broken_review(_preview, confirm, _cancel):
            confirm()
            raise RuntimeError(_TEXT)

        self.host.decide = broken_review
        refused = self.owner.review(self.prepare(_save()))
        self.assertIs(refused.status, Status.REFUSED)
        self.assertNotIn(_TEXT, repr(refused))
        self.assertFalse(self.store.writes)
        self.host.decide = _Host.select_confirm

        def broken_write(snapshot):
            self.store.publish(snapshot)
            raise RuntimeError(_TEXT)

        self.store.write_hook = broken_write
        ambiguous = self.owner.review(self.prepare(_save()))
        self.assertIs(ambiguous.status, Status.RECONCILIATION_REQUIRED)
        self.assertNotIn(_TEXT, repr(ambiguous))
        self.assertIs(self.owner.reconcile().status, Status.TARGET_OBSERVED)

    def test_wrong_thread_methods_leave_session_intact(self):
        session = self.prepare(_save())
        loads_before = self.store.loads
        admissions_before = tuple(self.host.admissions)
        statuses = []

        def call_owner():
            statuses.extend((self.owner.inspect().status,
                             self.owner.prepare(_clear(), expected_snapshot_revision=None).status,
                             self.owner.review(session).status, self.owner.cancel(session).status,
                             self.owner.reconcile().status))

        worker = Thread(target=call_owner)
        worker.start()
        worker.join()
        self.assertEqual(statuses, [Status.WRONG_THREAD] * 5)
        self.assertEqual(self.store.loads, loads_before)
        self.assertEqual(tuple(self.host.admissions), admissions_before)
        self.assertFalse(self.store.writes)
        self.assertIs(self.owner.review(session).status, Status.APPLIED)

    def test_wrong_thread_callback_supplies_no_selection(self):
        def decide(_preview, confirm, _cancel):
            worker = Thread(target=confirm)
            worker.start()
            worker.join()

        self.host.decide = decide
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.CANCELLED)
        self.assertFalse(self.store.writes)

    def test_reentrant_review_and_duplicate_selection_invalidate_outer_review(self):
        session = self.prepare(_save())
        nested = []

        def reenter(_preview, confirm, _cancel):
            nested.append(self.owner.review(session).status)
            confirm()

        self.host.decide = reenter
        self.assertIs(self.owner.review(session).status, Status.REENTRANT)
        self.assertEqual(nested, [Status.REENTRANT])

        def select_twice(_preview, confirm, cancel):
            confirm()
            cancel()

        self.host.decide = select_twice
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.REENTRANT)
        self.assertFalse(self.store.writes)

    def test_reentry_during_load_or_publication_keeps_failure_boundary(self):
        nested = []

        def reenter_load():
            nested.append(self.owner.inspect().status)

        self.store.load_hook = reenter_load
        self.assertIs(self.owner.prepare(_save(), expected_snapshot_revision=None).status, Status.REENTRANT)
        self.assertFalse(self.store.writes)
        self.store.load_hook = None

        def reenter_write(snapshot):
            nested.append(self.owner.inspect().status)
            self.store.publish(snapshot)
            return StoreStatus.OK

        self.store.write_hook = reenter_write
        self.assertIs(self.owner.review(self.prepare(_save())).status, Status.RECONCILIATION_REQUIRED)
        self.assertEqual(nested, [Status.REENTRANT, Status.REENTRANT])
        self.assertIs(self.owner.reconcile().status, Status.TARGET_OBSERVED)
        self.assertEqual(len(self.store.writes), 1)

    def test_malformed_or_foreign_storage_is_never_exposed_or_mutated(self):
        for loaded in (
            WindowsSnapshotLoadResultV1(StoreStatus.OK, MemoryStorageSnapshotV1(_OWNER), "invalid"),
            WindowsSnapshotLoadResultV1(StoreStatus.OK, MemoryStorageSnapshotV1(_OTHER), "f" * 64),
            WindowsSnapshotLoadResultV1(StoreStatus.MISSING, MemoryStorageSnapshotV1(_OWNER)),
            WindowsSnapshotLoadResultV1(StoreStatus.CORRUPT),
        ):
            with self.subTest(status=loaded.status):
                self.store.load_hook = lambda: loaded
                result = self.owner.inspect()
                self.assertIs(result.status, Status.REFUSED)
                self.assertIsNone(result.snapshot)
                self.assertIs(self.owner.prepare(_save(), expected_snapshot_revision=None).status,
                              Status.REFUSED)
        self.assertFalse(self.store.writes)


class _RecoveryHost(_Host):
    def __init__(self):
        super().__init__()
        self.recovery_admissions = []
        self.recovery = None

    def admitted_reconciliation_owner(self, operation, *, operation_id):
        self.recovery_admissions.append((operation, operation_id))
        return self.recovery(operation, operation_id) if self.recovery is not None else None


class _JournalShelf:
    """Model a private account store shared by owners. All persistence is simulated."""

    def __init__(self):
        self.states = {_OWNER: encode_mutation_journal_v1(MutationJournalV1(_OWNER))}
        self.held = set()
        self.trace = []
        self.audit = []
        self.before = self.after = self.read_fault = None

    @contextmanager
    def guard(self, owner_namespace):
        if owner_namespace in self.held:
            raise JournalBusy()
        self.held.add(owner_namespace)
        try:
            yield _JournalTurn(self, owner_namespace)
        finally:
            self.held.remove(owner_namespace)

    def state(self, owner_namespace=_OWNER):
        return decode_mutation_journal_v1(self.states[owner_namespace], owner_namespace=owner_namespace)


class _JournalTurn:
    def __init__(self, shelf, owner):
        self.shelf, self.owner = shelf, owner

    def load(self):
        assert self.owner in self.shelf.held
        if self.shelf.read_fault is not None:
            self.shelf.read_fault()
        return self.shelf.states.get(self.owner)

    def commitment(self, audit, *, prior_revision, snapshot):
        assert self.owner in self.shelf.held
        return snapshot_commitment_v1(b"k" * 32, owner_namespace=self.owner, audit=audit,
                                      prior_revision=prior_revision, snapshot=snapshot)

    def publish(self, encoded_state, *, expected_revision):
        assert self.owner in self.shelf.held
        state = decode_mutation_journal_v1(encoded_state, owner_namespace=self.owner)
        if self.shelf.before is not None:
            rejected = self.shelf.before(state)
            if rejected is not None:
                return rejected
        previous = self.shelf.state(self.owner)
        if previous.revision != expected_revision:
            return JournalRejected.CONFLICT
        stage = state.audit.stage
        legal = (previous.claim(state.audit, state.evidence) if stage is Stage.INTENT
                 else previous.finish(stage))
        assert state == legal
        self.shelf.states[self.owner] = encoded_state
        self.shelf.audit.append(state.audit)
        self.shelf.trace.append(stage)
        if self.shelf.after is not None:
            alternative = self.shelf.after(state)
            if alternative is not None:
                return alternative
        self.shelf.trace.append(("ack", stage))
        return JournalDurableAckV1(encoded_state)


class JournaledMemoryManagementOwnerTests(unittest.TestCase):
    def setUp(self):
        self.host = _RecoveryHost()
        self.store = _Store()
        self.shelf = _JournalShelf()
        self.ns = 10
        self.utc = 100
        self.owner = self.make_owner()

    def make_owner(self, host=None):
        return _MemoryManagementOwner(host=host or self.host, store=self.store, journal=self.shelf,
                                      monotonic_ns=lambda: self.ns, utc_seconds=lambda: self.utc)

    def prepare(self, draft=None, *, owner=None):
        owner = owner or self.owner
        return owner.prepare(draft or _save(), expected_snapshot_revision=self.store.revision)

    def apply(self, draft=None, *, owner=None):
        owner = owner or self.owner
        prepared = self.prepare(draft, owner=owner)
        self.assertIs(prepared.status, Status.PREPARED)
        return owner.review(prepared.session).status

    def admit_recovery(self):
        self.host.recovery = lambda operation, operation_id: self.host.identity

    def lose_write_result(self, snapshot):
        self.store.publish(snapshot)
        return StoreStatus.UNVERIFIED

    def test_audit_order_and_one_write_per_confirmed_change(self):
        def review(_preview, confirm, _cancel):
            self.shelf.trace.append("confirm")
            confirm()

        def write(_snapshot):
            self.assertEqual(self.shelf.held, {_OWNER})
            self.assertIs(self.shelf.state().audit.stage, Stage.INTENT)
            self.shelf.trace.append("write")

        self.host.decide = review
        self.store.write_hook = write
        self.store.load_hook = lambda: self.shelf.trace.append("read")
        self.assertIs(self.apply(), Status.APPLIED)
        trace = [entry for entry in self.shelf.trace if entry != "read"]
        self.assertEqual(trace, ["confirm", Stage.INTENT, ("ack", Stage.INTENT), "write",
                                 Stage.APPLIED, ("ack", Stage.APPLIED)])
        raw_trace = self.shelf.trace
        self.assertEqual(raw_trace[raw_trace.index("write") + 1], "read")
        intent, applied = self.shelf.audit
        self.assertEqual(replace(intent, stage=Stage.APPLIED), applied)
        self.assertIsNone(self.shelf.state().evidence)
        self.assertEqual(len(self.store.writes), 1)

    def test_save_correct_remove_and_clear_use_the_same_protocol(self):
        for draft in (_save(), _correct(), _remove(2), _save(_SECOND), _clear()):
            with self.subTest(draft=type(draft)):
                self.assertIs(self.apply(draft), Status.APPLIED)
        self.assertEqual([a.operation.name for a in self.shelf.audit[::2]],
                         ["SAVE", "CORRECT", "REMOVE", "SAVE", "CLEAR"])
        self.assertEqual(len({a.operation_id for a in self.shelf.audit}), 5)
        self.assertEqual(len(self.store.writes), 5)
        self.assertEqual(self.store.snapshot.records, ())
        self.assertIs(self.apply(_clear()), Status.NO_CHANGE)
        self.assertEqual(len(self.shelf.audit), 10)

    def test_cancel_publishes_no_intent(self):
        self.host.decide = lambda _preview, _confirm, cancel: cancel()
        self.assertIs(self.apply(), Status.CANCELLED)
        self.assertFalse(self.shelf.audit)
        self.assertFalse(self.store.writes)

    def test_missing_corrupt_foreign_and_unreadable_journal_fail_closed(self):
        for blob in (None, b"bad", encode_mutation_journal_v1(MutationJournalV1(_OTHER))):
            with self.subTest(blob=blob):
                self.shelf.states.pop(_OWNER, None)
                if blob is not None:
                    self.shelf.states[_OWNER] = blob
                self.assertIs(self.prepare().status, Status.REFUSED)
                self.assertIs(self.owner.reconcile().status, Status.REFUSED)
        self.shelf.states[_OWNER] = encode_mutation_journal_v1(MutationJournalV1(_OWNER))

        def unreadable():
            raise OSError(_TEXT)

        self.shelf.read_fault = unreadable
        result = self.prepare()
        self.assertIs(result.status, Status.REFUSED)
        self.assertNotIn(_TEXT, repr(result))
        self.assertEqual(self.store.loads, 0)
        self.assertFalse(self.store.writes)
        self.shelf.read_fault = None
        self.assertIs(self.prepare().status, Status.PREPARED)

    def test_atomic_claim_rejection_and_invalid_ack_never_enter_snapshot_write(self):
        for outcome, status in ((JournalRejected.CONFLICT, Status.STALE),
                                (JournalRejected.REFUSED, Status.REFUSED),
                                (True, Status.RECONCILIATION_REQUIRED),
                                (JournalDurableAckV1(b"different"), Status.RECONCILIATION_REQUIRED)):
            with self.subTest(outcome=outcome):
                self.shelf.before = lambda _state: outcome
                owner = self.make_owner()
                self.assertIs(self.apply(owner=owner), status)
                self.assertFalse(self.store.writes)
                self.assertEqual(self.shelf.state().revision, 0)
        self.assertFalse(self.shelf.audit)

    def test_lost_claim_ack_without_persisted_intent_cannot_cross_tenure(self):
        def fail_before_publication(_state):
            raise OSError(_TEXT)

        old = self.host.identity
        self.shelf.before = fail_before_publication
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.prepare().status, Status.RECONCILIATION_REQUIRED)
        self.admit_recovery()
        self.host.identity = _AdmittedOwner(_OWNER, object())
        self.assertIs(self.owner.reconcile().status, Status.OWNER_CHANGED)
        self.host.identity = old
        self.assertIs(self.owner.reconcile().status, Status.PRIOR_OBSERVED)
        self.assertFalse(self.shelf.audit)
        self.assertFalse(self.store.writes)

    def test_lost_claim_ack_after_persistence_recovers_prior_on_restart(self):
        def lose_ack(state):
            if state.audit.stage is Stage.INTENT:
                raise OSError(_TEXT)

        self.shelf.after = lose_ack
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        self.assertFalse(self.store.writes)
        self.assertIs(self.shelf.state().audit.stage, Stage.INTENT)
        restarted = self.make_owner()
        self.host.identity = _AdmittedOwner(_OWNER, object())
        self.assertIs(self.prepare(owner=restarted).status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(restarted.reconcile().status, Status.REFUSED)
        self.admit_recovery()
        self.assertIs(restarted.reconcile().status, Status.PRIOR_OBSERVED)
        self.assertEqual([a.stage for a in self.shelf.audit], [Stage.INTENT, Stage.PRIOR_OBSERVED])
        self.assertFalse(self.store.writes)

    def test_expiry_and_reentry_after_claim_leave_intent_and_prevent_effect(self):
        for fault in ("expiry", "reentry"):
            with self.subTest(fault=fault):
                def intervene(state):
                    if state.audit.stage is Stage.INTENT:
                        if fault == "expiry":
                            self.ns += _DEADLINE
                        else:
                            self.assertIs(self.owner.inspect().status, Status.REENTRANT)

                self.shelf.after = intervene
                self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
                self.assertFalse(self.store.writes)
                self.assertIs(self.shelf.state().audit.stage, Stage.INTENT)
                self.admit_recovery()
                self.assertIs(self.owner.reconcile().status, Status.PRIOR_OBSERVED)

    def test_active_writer_excludes_recovery_and_competing_prepared_writer(self):
        competitor = self.make_owner()
        competing_session = self.prepare(owner=competitor).session
        attempts = []

        def attempt_competition(_snapshot):
            attempts.append(competitor.reconcile().status)
            attempts.append(competitor.review(competing_session).status)
            attempts.append(self.prepare(owner=competitor).status)

        self.admit_recovery()
        self.store.write_hook = attempt_competition
        self.assertIs(self.apply(), Status.APPLIED)
        self.assertEqual(attempts, [Status.BUSY] * 3)
        self.assertEqual(len(self.store.writes), 1)
        self.assertEqual(self.shelf.state().revision, 2)

    def test_journal_revision_change_invalidates_review_even_if_snapshot_did_not_change(self):
        competitor = self.make_owner()
        competing_session = self.prepare(owner=competitor).session
        self.store.write_hook = lambda _snapshot: StoreStatus.BUSY
        self.assertIs(self.apply(), Status.BUSY)
        self.assertIs(self.shelf.state().audit.stage, Stage.WRITE_REJECTED)
        self.assertIs(competitor.review(competing_session).status, Status.STALE)
        self.assertEqual(len(self.store.writes), 1)

    def test_restart_recovery_requires_current_same_owner_operation_admission(self):
        self.store.write_hook = self.lose_write_result
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        operation_id = self.shelf.state().audit.operation_id
        self.host.identity = _AdmittedOwner(_OWNER, object())
        restarted = self.make_owner()
        before = self.store.loads
        self.assertIs(restarted.reconcile().status, Status.REFUSED)
        self.assertIs(self.make_owner(_Host()).reconcile().status, Status.REFUSED)
        self.host.recovery = lambda op, operation_id: _AdmittedOwner(_OTHER, self.host.identity.tenure)
        self.assertIs(restarted.reconcile().status, Status.OWNER_CHANGED)
        self.assertEqual(self.store.loads, before)
        self.host.recovery = lambda op, identifier: (
            self.host.identity if (op, identifier) == (Operation.SAVE, operation_id) else None
        )
        self.assertIs(restarted.reconcile().status, Status.TARGET_OBSERVED)
        self.assertTrue(all(call == (Operation.SAVE, operation_id) for call in self.host.recovery_admissions))
        self.assertEqual([a.stage for a in self.shelf.audit], [Stage.INTENT, Stage.TARGET_OBSERVED])
        self.assertEqual(len(self.host.reviews), 1)
        self.assertEqual(len(self.store.writes), 1)

    def test_foreign_account_cannot_recover_bound_pending_intent(self):
        self.store.write_hook = self.lose_write_result
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        self.host.identity = _AdmittedOwner(_OTHER, object())
        self.admit_recovery()
        # Even if routed to the wrong account's bytes, the owner binding refuses.
        self.shelf.states[_OTHER] = self.shelf.states[_OWNER]
        before = self.store.loads
        self.assertIs(self.make_owner().reconcile().status, Status.REFUSED)
        self.assertIs(self.owner.reconcile().status, Status.OWNER_CHANGED)
        self.assertEqual(self.store.loads, before)
        self.assertFalse(self.host.recovery_admissions)
        self.assertIs(self.shelf.state().audit.stage, Stage.INTENT)

    def test_tenure_change_during_recovery_readback_preserves_pending_intent(self):
        self.store.write_hook = self.lose_write_result
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        self.admit_recovery()

        def replace_tenure():
            self.host.identity = _AdmittedOwner(_OWNER, object())

        self.store.load_hook = replace_tenure
        self.assertIs(self.make_owner().reconcile().status, Status.OWNER_CHANGED)
        self.assertIs(self.shelf.state().audit.stage, Stage.INTENT)
        self.assertEqual(len(self.store.writes), 1)

    def test_terminal_failure_leaves_durable_intent_for_readback_only_recovery(self):
        self.shelf.before = lambda state: JournalRejected.REFUSED if state.audit.stage is Stage.APPLIED else None
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.shelf.state().audit.stage, Stage.INTENT)
        restarted = self.make_owner()
        self.admit_recovery()
        self.assertIs(restarted.reconcile().status, Status.TARGET_OBSERVED)
        self.assertIs(self.shelf.state().audit.stage, Stage.TARGET_OBSERVED)
        self.assertEqual(len(self.store.writes), 1)

    def test_interruption_after_effect_is_reconciled_without_entering_write_again(self):
        def interrupted(snapshot):
            self.store.publish(snapshot)
            raise SystemExit("Synthetic process interruption")

        self.store.write_hook = interrupted
        prepared = self.prepare()
        with self.assertRaises(SystemExit):
            self.owner.review(prepared.session)
        self.assertFalse(self.shelf.held)
        self.assertEqual([a.stage for a in self.shelf.audit], [Stage.INTENT])
        self.host.identity = _AdmittedOwner(_OWNER, object())
        self.admit_recovery()
        self.assertIs(self.make_owner().reconcile().status, Status.TARGET_OBSERVED)
        self.assertEqual(len(self.store.writes), 1)

    def test_recovery_terminal_ack_loss_preserves_outcome_without_republication(self):
        self.store.write_hook = lambda _snapshot: StoreStatus.UNVERIFIED
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        self.admit_recovery()
        restarted = self.make_owner()
        self.shelf.after = lambda state: False if state.audit.stage is Stage.PRIOR_OBSERVED else None
        self.assertIs(restarted.reconcile().status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.prepare(owner=restarted).status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(restarted.reconcile().status, Status.PRIOR_OBSERVED)
        self.assertEqual([a.stage for a in self.shelf.audit], [Stage.INTENT, Stage.PRIOR_OBSERVED])
        self.assertEqual(len(self.store.writes), 1)

    def test_lost_terminal_ack_requires_explicit_observation_without_duplicate_event(self):
        def lose_ack(state):
            if state.audit.stage is Stage.APPLIED:
                raise OSError(_TEXT)

        self.shelf.after = lose_ack
        self.assertIs(self.apply(), Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.shelf.state().audit.stage, Stage.APPLIED)
        self.assertIs(self.prepare(_clear()).status, Status.RECONCILIATION_REQUIRED)
        self.host.identity = _AdmittedOwner(_OWNER, object())
        self.admit_recovery()
        self.assertIs(self.owner.reconcile().status, Status.TARGET_OBSERVED)
        self.assertEqual([a.stage for a in self.shelf.audit], [Stage.INTENT, Stage.APPLIED])
        self.assertEqual(len(self.store.writes), 1)
        self.assertIs(self.prepare(_clear(), owner=self.make_owner()).status, Status.PREPARED)

    def test_divergent_content_or_wrong_revision_cannot_close_pending_intent(self):
        self.assertIs(self.apply(), Status.APPLIED)
        prior = self.store.snapshot

        def publish_at_wrong_revision(snapshot):
            self.store.snapshot = snapshot
            return StoreStatus.OK

        self.store.write_hook = publish_at_wrong_revision
        self.assertIs(self.apply(_clear()), Status.RECONCILIATION_REQUIRED)
        target = self.store.snapshot
        self.admit_recovery()
        restarted = self.make_owner()
        self.assertIs(restarted.reconcile().status, Status.RECONCILIATION_REQUIRED)
        self.store.publish(prior)  # Matching content alone cannot establish the prior.
        self.assertIs(restarted.reconcile().status, Status.RECONCILIATION_REQUIRED)
        self.store.snapshot = None  # An absent file is not a present empty target.
        self.assertIs(restarted.reconcile().status, Status.RECONCILIATION_REQUIRED)
        self.assertIs(self.prepare(owner=restarted).status, Status.RECONCILIATION_REQUIRED)
        self.store.publish(target)
        self.assertIs(restarted.reconcile().status, Status.TARGET_OBSERVED)
        self.assertEqual(len(self.store.writes), 2)


if __name__ == "__main__":
    unittest.main()
