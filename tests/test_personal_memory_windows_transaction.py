"""Orchestration tests and native candidate process-termination qualification.

Native checkpoints observe the real acknowledgement path while NTFS stays
running. The isolated fixtures exercise process death only.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import os
from pathlib import Path
from queue import Queue
import re
import subprocess
import sys
from threading import Thread
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from nayeon.memory import windows_memory_transaction as transaction
from nayeon.memory.management_owner import (
    MemoryManagementOperation as Operation,
    _AdmittedOwner,
    _MemoryManagementOwner,
)
from nayeon.memory.management_owner import MemoryManagementStatus as Management
from nayeon.memory.mutation_journal import (
    JournalBusy,
    JournalDurableAckV1,
    JournalRejected,
    MutationAuditV1,
    MutationEvidenceV1,
    MutationKind,
    MutationStage as Stage,
    decode_mutation_journal_v1,
    encode_mutation_journal_v1,
)
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1
from tests.test_personal_memory_management_owner import _RecoveryHost, _correct, _save
from tests.test_personal_memory_windows_journal_protection import _states
from tests.test_personal_memory_windows_mutation_journal import (
    _FIXTURE_BASE_ENV,
    _JournalFilesystem,
    _NativeJournalFixture,
    _fixture_base,
    _provision_synthetic,
)
from tests.test_personal_memory_windows_snapshot_protection import _FakeDpapi, _resolved
from tests.test_personal_memory_windows_snapshot_store import _OWNER, _OTHER_SID, _changed_snapshot


_fs, _native_journal = transaction._fs, transaction._journal
# The frozen Tk tests import this fixture API for their in-memory filesystem.
_journal = SimpleNamespace(_provision=_provision_synthetic, _Turn=_native_journal._Turn,
                           _protection=_native_journal._protection)
_Port = transaction._WindowsMemoryTransaction
_Store = _fs.WindowsSnapshotStoreStatus
_OPT_IN = "NAYEON_MEMORY_TRANSACTION_NATIVE_FIXTURE"
_NATIVE = sys.platform == "win32" and os.environ.get(_OPT_IN) == "1"
_DIRECTORIES = {_native_journal._DIRECTORY, _fs._DIRECTORY}


def _fixture_ack(turn, encoded, *, expected_revision):
    native = turn._custody.native
    if type(native) is not transaction._BoundNative or type(native._native) is not _DualFilesystem:
        raise _native_journal._CustodyRefused()
    result = turn._publish_verified(encoded, expected_revision=expected_revision)
    if result is not None:
        return result
    if turn.load() != encoded:
        raise _native_journal._CustodyRefused()
    # This assertion models exact restart acknowledgement solely in this fixture.
    return JournalDurableAckV1(encoded)


def _owner(port, namespace):
    host = _RecoveryHost()
    host.identity = _AdmittedOwner(namespace, object())
    return _MemoryManagementOwner(host=host, store=port, journal=port,
                                  monotonic_ns=lambda: 10, utc_seconds=lambda: 100), host


def _draft(namespace, *, update=False):
    if update:
        return replace(_correct(), owner_namespace=namespace)
    save = _save()
    return replace(save, owner_namespace=namespace, candidate=replace(save.candidate, owner_namespace=namespace))


def _apply(owner, draft, revision):
    prepared = owner.prepare(draft, expected_snapshot_revision=revision)
    if prepared.status is not Management.PREPARED:
        raise AssertionError(prepared.status)
    return owner.review(prepared.session).status


def _state(port, namespace):
    with port.guard(namespace) as turn:
        return decode_mutation_journal_v1(turn.load(), owner_namespace=namespace)


class _DualFilesystem(_JournalFilesystem):
    """Reuse both filesystem models with one exclusive handle per directory."""

    def __init__(self):
        super().__init__()
        self.writers = {}

    def open_child(self, parent, name, **kwargs):
        directory = self.handles[parent].path
        self.writer = self.writers.get(directory)
        try:
            handle = super().open_child(parent, name, **kwargs)
            if kwargs.get("exclusive") and handle is not None:
                self.writers[directory] = handle
            return handle
        finally:
            self.writer = None

    def close(self, handle):
        directory = self.handles[handle].path.rsplit("\\", 1)[0]
        if self.writers.get(directory) == handle:
            del self.writers[directory]
        super().close(handle)

    def publish_new(self, handle, parent, name):
        self.writer = self.writers.get(self.handles[parent].path)
        try:
            return super().publish_new(handle, parent, name)
        finally:
            self.writer = None

    def mark_for_deletion(self, handle):
        directory = self.handles[handle].path.rsplit("\\", 1)[0]
        self.writer = self.writers.get(directory)
        try:
            super().mark_for_deletion(handle)
        finally:
            self.writer = None


class WindowsMemoryTransactionTests(unittest.TestCase):
    def setUp(self):
        self.native = _DualFilesystem()
        self.addCleanup(self.assertFalse, self.native.handles)
        self.addCleanup(self.assertFalse, self.native.writers)
        dpapi = _native_journal._protection._dpapi
        self.enterContext(patch.object(dpapi.sys, "platform", "win32"))
        self.enterContext(patch.object(dpapi, "resolve_current_windows_memory_owner_v1",
                                       side_effect=lambda: _resolved(self.native.identity_now.namespace)))
        self.enterContext(patch.object(dpapi, "_WindowsDpapi", return_value=_FakeDpapi()))
        self.namespace = _OWNER.namespace
        self.port = _Port(self.native)
        self.owner, self.host = _owner(self.port, self.namespace)
        self.draft = _draft(self.namespace)
        self.target = _changed_snapshot(self.namespace)
        _provision_synthetic(self.native, self.namespace)
        self.native.effects.clear()

    def _claim(self, turn):
        before = decode_mutation_journal_v1(turn.load(), owner_namespace=self.namespace)
        audit = MutationAuditV1(uuid4().hex, MutationKind.SAVE, Stage.INTENT)
        evidence = MutationEvidenceV1(
            None, turn.commitment(audit, prior_revision=None, snapshot=MemoryStorageSnapshotV1(self.namespace)),
            turn.commitment(audit, prior_revision=None, snapshot=self.target),
        )
        intent = before.claim(audit, evidence)
        return intent, turn.publish(encode_mutation_journal_v1(intent), expected_revision=before.revision)

    def _restart(self):
        port = _Port(self.native)
        owner, host = _owner(port, self.namespace)
        return owner, host

    def test_unadapted_native_endpoint_is_refused_before_identity_or_io(self):
        native = object.__new__(_fs._WindowsNative)
        with patch.object(_fs._WindowsNative, "identity", side_effect=AssertionError), self.assertRaises(
                _native_journal._CustodyRefused):
            _Port(native)

    def test_closed_production_factory_ignores_native_fixture_opt_in(self):
        with patch.dict(os.environ, {_OPT_IN: "1"}), patch.object(
            _fs._WindowsNative, "__init__", side_effect=AssertionError("native adapter initialized"),
        ):
            with self.assertRaises(_native_journal._CustodyRefused):
                _Port._for_production_candidate(1, require_current=lambda: self.fail("admission read"))

    def test_production_ack_refusal_never_enters_snapshot_effect(self):
        self.assertIs(_apply(self.owner, self.draft, None), Management.REFUSED)
        self.assertEqual(_state(self.port, self.namespace).revision, 0)
        self.assertEqual(self.native.effects, [])

    def test_explicit_review_claim_effect_readback_terminal_for_create_and_update(self):
        trace = []
        operate = _fs._operate

        def instrumented_publish(turn, encoded, *, expected_revision):
            result = _fixture_ack(turn, encoded, expected_revision=expected_revision)
            state = decode_mutation_journal_v1(encoded, owner_namespace=self.namespace)
            trace.append(state.audit.stage)
            return result

        def instrumented_snapshot(native, *args, **kwargs):
            if kwargs:
                self.assertIn(self.native.folder + "\\" + _native_journal._DIRECTORY, self.native.writers)
                trace.append("create" if kwargs.get("create") else "update")
            result = operate(native, *args, **kwargs)
            if not kwargs and trace and trace[-1] in ("create", "update"):
                self.assertIn(self.native.folder + "\\" + _native_journal._DIRECTORY, self.native.writers)
                trace.append("readback")
            return result

        def confirm(_preview, accept, _cancel):
            trace.append("confirm")
            accept()

        self.host.decide = confirm
        with patch.object(_native_journal._Turn, "publish", instrumented_publish), patch.object(
                _fs, "_operate", instrumented_snapshot):
            self.assertIs(_apply(self.owner, self.draft, None), Management.APPLIED)
            previous = self.port.load().revision
            self.assertIs(_apply(self.owner, _draft(self.namespace, update=True), previous), Management.APPLIED)
        self.assertEqual(trace, ["confirm", Stage.INTENT, "create", "readback", Stage.APPLIED,
                                 "confirm", Stage.INTENT, "update", "readback", Stage.APPLIED])
        self.assertNotEqual(self.port.load().revision, previous)
        terminal = _state(self.port, self.namespace)
        self.assertEqual(terminal.revision, 4)
        self.assertIsNone(terminal.evidence)

    def test_published_intent_with_wrong_ack_is_readback_only_after_restart(self):
        def wrong_ack(turn, encoded, *, expected_revision):
            _fixture_ack(turn, encoded, expected_revision=expected_revision)
            return JournalDurableAckV1(encoded[:-1])

        with patch.object(_native_journal._Turn, "publish", wrong_ack):
            self.assertIs(_apply(self.owner, self.draft, None), Management.RECONCILIATION_REQUIRED)
        intent = _state(self.port, self.namespace)
        self.assertIs(intent.audit.stage, Stage.INTENT)
        self.assertIs(self.port.load().status, _Store.MISSING)
        owner, host = self._restart()
        self.assertIs(owner.reconcile().status, Management.REFUSED)
        host.recovery = lambda operation, operation_id: host.identity
        with patch.object(_native_journal._Turn, "publish", _fixture_ack):
            self.assertIs(owner.reconcile().status, Management.PRIOR_OBSERVED)
        self.assertIs(self.port.load().status, _Store.MISSING)
        self.assertTrue(all(path.startswith(self.native.folder + "\\" + _native_journal._DIRECTORY)
                            for _, path, *_ in self.native.effects))

    def test_exact_ack_without_authenticated_publication_never_enters_effect(self):
        def false_ack(_turn, encoded, *, expected_revision):
            return JournalDurableAckV1(encoded)

        with patch.object(_native_journal._Turn, "publish", false_ack):
            self.assertIs(_apply(self.owner, self.draft, None), Management.RECONCILIATION_REQUIRED)
        self.assertEqual(self.native.effects, [])
        self.assertEqual(_state(self.port, self.namespace).revision, 0)

    def test_wrong_target_and_stale_revision_cannot_spend_ack(self):
        for status, effect in (
            (_Store.REFUSED, lambda: self.port.create(_changed_snapshot_with_other_text(self.namespace))),
            (_Store.CONFLICT, lambda: self.port.update(self.target, expected_revision="0" * 64)),
        ):
            with self.subTest(status=status), patch.object(_native_journal._Turn, "publish", _fixture_ack):
                with self.port.guard(self.namespace) as turn:
                    intent, ack = self._claim(turn)
                    self.assertIs(type(ack), JournalDurableAckV1)
                    self.assertIs(self.port.load().status, _Store.MISSING)
                    self.assertIs(effect(), status)
                    self.assertIs(self.port.create(self.target), _Store.REFUSED)
                with self.port.guard(self.namespace) as turn:
                    self.assertIs(self.port.load().status, _Store.MISSING)
                    terminal = encode_mutation_journal_v1(intent.finish(Stage.PRIOR_OBSERVED))
                    self.assertIs(type(turn.publish(terminal, expected_revision=intent.revision)), JournalDurableAckV1)
        self.assertIs(self.port.load().status, _Store.MISSING)

    def test_cross_thread_reentry_and_released_turn_cannot_write(self):
        failures = Queue()
        guard = self.port.guard(self.namespace)

        def cross_thread():
            for operation in (lambda: self.port.create(self.target), lambda: guard.__exit__(None, None, None)):
                try:
                    operation()
                except _native_journal._CustodyRefused:
                    failures.put("refused")

        with patch.object(_native_journal._Turn, "publish", _fixture_ack):
            with guard as turn:
                self._claim(turn)
                with self.assertRaises(_native_journal._CustodyRefused), self.port.guard(self.namespace):
                    self.fail("reentrant turn entered")
                worker = Thread(target=cross_thread)
                worker.start()
                worker.join(timeout=5)
                self.assertEqual(failures.get(timeout=5), "refused")
                self.assertEqual(failures.get(timeout=5), "refused")
            with self.assertRaises(_native_journal._CustodyRefused):
                turn.load()
            self.assertIs(self.port.create(self.target), _Store.REFUSED)
            with self.port.guard(self.namespace):
                self.assertIs(self.port.create(self.target), _Store.REFUSED)

    def test_guard_cannot_release_during_synchronous_snapshot_effect(self):
        guard = self.port.guard(self.namespace)

        def during_rename(_node, destination):
            if "\\" + _fs._DIRECTORY + "\\" in destination:
                with self.assertRaises(_native_journal._CustodyRefused):
                    guard.__exit__(None, None, None)
                with self.assertRaises(JournalBusy), _Port(self.native).guard(self.namespace):
                    self.fail("second port entered during the effect")

        with patch.object(_native_journal._Turn, "publish", _fixture_ack), guard as turn:
            intent, _ = self._claim(turn)
            self.port.load()
            self.native.publish_hook = during_rename
            self.assertIs(self.port.create(self.target), _Store.OK)
            self.assertIs(self.port.load().status, _Store.OK)
            terminal = encode_mutation_journal_v1(intent.finish(Stage.APPLIED))
            self.assertIs(type(turn.publish(terminal, expected_revision=1)), JournalDurableAckV1)

    def test_same_namespace_with_different_sid_and_wrong_namespace_refuse(self):
        with self.assertRaises(_native_journal._CustodyRefused), self.port.guard("f" * 32):
            self.fail("wrong account entered")
        with patch.object(_native_journal._Turn, "publish", _fixture_ack), self.port.guard(self.namespace) as turn:
            self._claim(turn)
            self.port.load()
            self.native.identity_now = replace(_OWNER, sid=_OTHER_SID)
            try:
                with self.assertRaises(_native_journal._CustodyRefused):
                    self.port.create(self.target)
            finally:
                self.native.identity_now = _OWNER
        self.assertIs(self.port.load().status, _Store.MISSING)

    def test_uncertain_native_effect_requires_fresh_verified_readback(self):
        def fail_after_snapshot_rename(_node, destination):
            if "\\" + _fs._DIRECTORY + "\\" in destination:
                self.native.fail_final_open = True

        self.native.publish_hook = fail_after_snapshot_rename
        with patch.object(_native_journal._Turn, "publish", _fixture_ack):
            self.assertIs(_apply(self.owner, self.draft, None), Management.RECONCILIATION_REQUIRED)
            self.native.publish_hook = None
            self.native.fail_final_open = False
            self.assertIs(_state(self.port, self.namespace).audit.stage, Stage.INTENT)
            owner, host = self._restart()
            host.recovery = lambda operation, operation_id: host.identity
            revision = self.port.load().revision
            self.assertIs(owner.reconcile().status, Management.TARGET_OBSERVED)
            self.assertEqual(self.port.load().revision, revision)
            self.assertIs(_state(self.port, self.namespace).audit.stage, Stage.TARGET_OBSERVED)

    def test_divergent_readback_never_closes_pending_intent(self):
        with patch.object(_native_journal._Turn, "publish", _fixture_ack), self.port.guard(self.namespace) as turn:
            self._claim(turn)
        # Simulate an out-of-protocol writer in the in-memory filesystem only.
        self.assertIs(_fs._operate(self.native, _changed_snapshot_with_other_text(self.namespace), create=True).status,
                      _Store.OK)
        owner, host = self._restart()
        host.recovery = lambda operation, operation_id: host.identity
        with patch.object(_native_journal._Turn, "publish", _fixture_ack):
            self.assertIs(owner.reconcile().status, Management.RECONCILIATION_REQUIRED)
        self.assertIs(_state(self.port, self.namespace).audit.stage, Stage.INTENT)

    def test_terminal_requires_same_guard_observation_and_matching_stage(self):
        self.assertIs(self.port.load().status, _Store.MISSING)
        with patch.object(_native_journal._Turn, "publish", _fixture_ack):
            with self.port.guard(self.namespace) as turn:
                intent, _ = self._claim(turn)
            terminal = encode_mutation_journal_v1(intent.finish(Stage.PRIOR_OBSERVED))
            false_terminal = encode_mutation_journal_v1(intent.finish(Stage.TARGET_OBSERVED))
            with self.port.guard(self.namespace) as turn:
                self.assertIs(turn.publish(terminal, expected_revision=0), JournalRejected.CONFLICT)
                self.assertIs(turn.publish(terminal, expected_revision=1), JournalRejected.REFUSED)
                self.assertIs(self.port.load().status, _Store.MISSING)
                self.assertIs(turn.publish(false_terminal, expected_revision=1), JournalRejected.REFUSED)
                self.assertIs(type(turn.publish(terminal, expected_revision=1)), JournalDurableAckV1)


def _changed_snapshot_with_other_text(namespace):
    original = _changed_snapshot(namespace)
    return replace(original, records=(replace(original.records[0], text="Another synthetic record"),))


class _NativeTransactionFixture(_NativeJournalFixture):
    """Pin one fresh private NTFS sibling and track both stores by file ID."""

    def __init__(self, stack, *, leaf=None, root_id=None):
        if not _NATIVE:
            raise _native_journal._CustodyRefused()
        _fs._WindowsNative.__init__(self)
        self.fixture_path = None
        self.fixture_base = _fixture_base()
        self.owner = self.identity()
        self.created = {}
        self.parents = {}
        self.report_create = None
        self.checkpoint = None
        self.phase = None
        self.snapshot_read_only = False
        self.fail_journal_reopen = False
        self.fail_snapshot_read = False
        self.journal_destination_read = False
        self.initial_flushes = 0
        profile, path, self.volume = _fs._profile(self, stack, self.owner)
        if leaf is None:
            self.leaf = ".nayeon-transaction-test-" + uuid4().hex
            root = self.open_child(profile, self.leaf, directory=True, create=self.owner)
        else:
            if (not re.fullmatch(r"\.nayeon-transaction-test-[0-9a-f]{32}", leaf)
                    or not re.fullmatch(r"[0-9a-f]{48}", root_id or "")):
                raise _native_journal._CustodyRefused()
            self.leaf = leaf
            root = self.open_child(profile, leaf, directory=True)
        path += "\\" + self.leaf
        try:
            evidence = self._inspect_owned(root, path, directory=True)
            verified_id = f"{evidence.volume:016x}{evidence.file_id.hex()}"
            if leaf is not None and verified_id != root_id:
                raise _native_journal._CustodyRefused()
            if leaf is None:
                stack.callback(self._cleanup, profile, path, evidence)
            stack.callback(self.close, root)  # Release the pin before exact cleanup.
        except BaseException:
            self.close(root)
            raise
        self.root_id = verified_id
        self.root_evidence = evidence
        self.fixture_path = path

    def open_child(self, parent, name, **kwargs):
        if self.fixture_path is None:
            return _fs._WindowsNative.open_child(self, parent, name, **kwargs)
        directory = kwargs.get("directory", False) and name in _DIRECTORIES
        scope = name if directory else self.parents.get(parent)
        if directory:
            self._inspect_owned(parent, self.fixture_path, directory=True)
        if (self.fail_journal_reopen and self.journal_destination_read and scope == _native_journal._DIRECTORY
                and kwargs.get("delete_access")):
            raise _fs._Refused(_Store.UNVERIFIED)
        if self.fail_snapshot_read and scope == _fs._DIRECTORY and name in _fs._SLOTS:
            raise _fs._Refused(_Store.UNVERIFIED)
        creating = kwargs.get("create") is not None
        leaf = "-" if directory else name
        if creating:
            self._check_creation(scope, leaf)
        if self.snapshot_read_only and scope == _fs._DIRECTORY and (creating or kwargs.get("exclusive")):
            raise AssertionError("snapshot write access during readback")
        handle = _fs._WindowsNative.open_child(self, parent, name, **kwargs)
        if handle is None:
            return None
        try:
            if scope == _native_journal._DIRECTORY and kwargs.get("verify_publication"):
                self.journal_destination_read = True
            if directory:
                self.parents[handle] = scope
            if creating:
                path = self.fixture_path + "\\" + scope
                evidence = self._inspect_owned(handle, path if directory else path + "\\" + leaf,
                                               directory=directory)
                self._remember(scope, leaf, evidence)
                if self.report_create is not None:
                    self.report_create(scope, leaf, evidence.file_id.hex())
                if self.phase == "initial" and self.checkpoint is not None:
                    step = {"-": "directory", _native_journal._WRITER: "guard", _native_journal._KEY: "key"}
                    self.checkpoint(step.get(leaf, "initial-stage") + "-created")
        except BaseException:
            self.close(handle)
            raise
        return handle

    def close(self, handle):
        self.parents.pop(handle, None)
        super().close(handle)

    def publish_new(self, handle, parent, name):
        scope = self.parents[parent]
        if scope == _fs._DIRECTORY:
            if self.snapshot_read_only:
                raise AssertionError("snapshot publication during readback")
            phase = "snapshot"
        else:
            phase = self.phase
        if self.checkpoint is not None:
            self.checkpoint(f"{phase}-before-rename")
        super().publish_new(handle, parent, name)
        if self.checkpoint is not None:
            self.checkpoint(f"{phase}-after-rename")

    def write_and_flush(self, handle, envelope):
        super().write_and_flush(handle, envelope)
        if self.phase == "initial" and self.checkpoint is not None:
            self.initial_flushes += 1
            self.checkpoint("key-flushed" if self.initial_flushes == 1 else "initial-stage-flushed")

    def _check_creation(self, scope, leaf):
        fixed = {_fs._WRITER, "-"}
        if scope == _native_journal._DIRECTORY:
            fixed.add(_native_journal._KEY)
        if (scope not in _DIRECTORIES or (leaf not in fixed
                and not re.fullmatch(r"\.pending-[0-9a-f]{32}\.dpapi", leaf))):
            raise AssertionError("unexpected fixture creation identity")

    def _remember(self, scope, leaf, evidence):
        self._check_creation(scope, leaf)
        if (scope, leaf) in self.created:
            raise AssertionError("duplicate fixture creation identity")
        self.created[scope, leaf] = evidence

    def _cleanup(self, profile, path, evidence):
        root = self._with_delete(profile, self.leaf, directory=True)
        if root is None:
            raise _native_journal._CustodyRefused()
        try:
            self._matches(root, path, (evidence,), directory=True)
            for scope in sorted(_DIRECTORIES):
                created = self.created.get((scope, "-"))
                if created is not None:
                    self._cleanup_store(root, scope, path + "\\" + scope, created)
            self.mark_for_deletion(root)
        finally:
            self.close(root)
        remaining = self.open_child(profile, self.leaf, directory=True, optional=True)
        if remaining is not None:
            self.close(remaining)
            raise _native_journal._CustodyRefused()

    def _cleanup_store(self, root, scope, path, created):
        parent = self._with_delete(root, scope, directory=True)
        if parent is None:
            raise _native_journal._CustodyRefused()
        try:
            self._matches(parent, path, (created,), directory=True)
            stages = []
            for (directory, leaf), evidence in self.created.items():
                if directory == scope and leaf != "-":
                    self._cleanup_leaf(parent, path, leaf, (evidence,))
                    if leaf.startswith(".pending-"):
                        stages.append(evidence)
            for slot in _fs._SLOTS:
                self._cleanup_leaf(parent, path, slot, stages)
            self.mark_for_deletion(parent)
        finally:
            self.close(parent)


_CUTS = (
    ("intent-before-rename", 0, None),
    ("intent-after-rename", 1, Management.PRIOR_OBSERVED),
    ("intent-acknowledged", 1, Management.PRIOR_OBSERVED),
    ("snapshot-before-rename", 1, Management.PRIOR_OBSERVED),
    ("snapshot-after-rename", 1, Management.TARGET_OBSERVED),
    ("snapshot-effect-returned", 1, Management.TARGET_OBSERVED),
    ("snapshot-readback-verified", 1, Management.TARGET_OBSERVED),
    ("terminal-before-rename", 1, Management.TARGET_OBSERVED),
    ("terminal-after-rename", 2, None),
    ("terminal-acknowledged", 2, None),
)

_PROVISION_CUTS = (
    ("directory-created", False, False),
    ("guard-created", True, False),
    ("key-created", True, False),
    ("key-flushed", True, False),
    ("initial-stage-created", True, False),
    ("initial-stage-flushed", True, False),
    ("initial-before-rename", True, False),
    ("initial-after-rename", True, True),
    ("provisioning-returned", False, True),
)


def _provision_candidate(native, namespace):
    with _native_journal._admit_create_only_provisioning(native, namespace) as admission:
        _native_journal._provision(native, namespace, admission=admission)


def _transaction_child(leaf, root_id, mode, cut):
    cuts = _PROVISION_CUTS if mode == "provision" else _CUTS
    if not _NATIVE or mode not in ("create", "update", "provision") or cut not in {row[0] for row in cuts}:
        raise _native_journal._CustodyRefused()

    def created(scope, name, file_id):
        print("created", scope, name, file_id, flush=True)
        if sys.stdin.buffer.read(1) != b"+":
            raise _native_journal._CustodyRefused()

    def checkpoint(boundary):
        if cut == boundary:
            print("paused", boundary, flush=True)
            sys.stdin.buffer.read(1)  # Parent holds stdin open and terminates this exact child.
            raise AssertionError("fixture pause returned")

    with ExitStack() as stack:
        native = _NativeTransactionFixture(stack, leaf=leaf, root_id=root_id)
        native.report_create, native.checkpoint = created, checkpoint
        namespace = native.owner.namespace
        candidate = native.candidate(stack)
        if mode == "provision":
            native.phase = "initial"
            _provision_candidate(candidate, namespace)
            checkpoint("provisioning-returned")
            raise AssertionError("expected provisioning boundary was not reached")

        port = _Port._for_isolated_candidate(candidate)
        owner, _ = _owner(port, namespace)
        operate, publish = _fs._operate, transaction._TransactionTurn.publish
        verify = transaction._TransactionTurn._verify_snapshot

        def acknowledged(turn, encoded, *, expected_revision):
            state = decode_mutation_journal_v1(encoded, owner_namespace=namespace)
            native.phase = "intent" if state.evidence is not None else "terminal"
            result = publish(turn, encoded, expected_revision=expected_revision)
            if type(result) is JournalDurableAckV1:
                checkpoint(f"{native.phase}-acknowledged")
            return result

        def observe_effect(adapter, snapshot=None, **kwargs):
            result = operate(adapter, snapshot, **kwargs)
            if kwargs:
                if result.status is not _Store.OK:
                    raise AssertionError(result.status)
                checkpoint("snapshot-effect-returned")
            return result

        def observe_verification(turn, intent, stage):
            result = verify(turn, intent, stage)
            if result:
                checkpoint("snapshot-readback-verified")
            return result

        with patch.object(transaction._TransactionTurn, "publish", acknowledged), patch.object(
                transaction._TransactionTurn, "_verify_snapshot", observe_verification), patch.object(
                _fs, "_operate", observe_effect):
            _apply(owner, _draft(namespace, update=mode == "update"), port.load().revision)
        raise AssertionError("expected fixture boundary was not reached")


@unittest.skipUnless(_NATIVE, "requires opt-in isolated Windows NTFS transaction fixture")
class NativeWindowsMemoryTransactionFixtureTests(unittest.TestCase):
    def _open(self, stack):
        fixture = _NativeTransactionFixture(stack)
        native = fixture.candidate(stack)
        namespace = fixture.owner.namespace
        _provision_candidate(native, namespace)
        return fixture, native, namespace, _Port._for_isolated_candidate(native)

    def _terminate_at(self, native, mode, cut, *, guard_held=True):
        code = ("from tests.test_personal_memory_windows_transaction import _transaction_child; "
                "import sys; _transaction_child(*sys.argv[1:])")
        env = {"SystemRoot": os.environ["SystemRoot"], "PYTHONDONTWRITEBYTECODE": "1",
               _OPT_IN: "1", _FIXTURE_BASE_ENV: native.fixture_base}
        with ExitStack() as stack:
            child = subprocess.Popen([sys.executable, "-B", "-c", code, native.leaf, native.root_id, mode, cut],
                                     cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
            stack.callback(child.stdin.close)
            stack.callback(child.stdout.close)
            messages = Queue()

            def read():
                for line in iter(child.stdout.readline, b""):
                    messages.put(line)
                messages.put(b"")

            reader = Thread(target=read, daemon=True)
            try:
                reader.start()
                deadline = monotonic() + 30
                for _ in range(16):
                    message = messages.get(timeout=max(0, deadline - monotonic())).decode("ascii").split()
                    if message == ["paused", cut]:
                        break
                    self.assertEqual(len(message), 4, "child did not reach the cut")
                    event, scope, leaf, file_id = message
                    self.assertEqual(event, "created")
                    self.assertRegex(file_id, r"\A[0-9a-f]{32}\Z")
                    native._remember(scope, leaf, _fs._Evidence(native.volume, bytes.fromhex(file_id), 0))
                    child.stdin.write(b"+")
                    child.stdin.flush()
                else:
                    self.fail("child exceeded the bounded creation trace")
                self.assertIsNone(child.poll())
                if guard_held:
                    contender = _Port(native)
                    with self.assertRaises(JournalBusy), contender.guard(native.owner.namespace):
                        self.fail("live writer lost the journal guard")
            finally:
                if child.poll() is None:
                    child.kill()  # Windows Popen uses the original process handle.
                child.wait(timeout=10)
                if reader.ident is not None:
                    reader.join(timeout=5)
            self.assertEqual(child.returncode, 1)
            self.assertFalse(reader.is_alive())

    def _assert_cut(self, mode, cut, journal_delta, recovery):
        with ExitStack() as stack:
            native = _NativeTransactionFixture(stack)
            namespace = native.owner.namespace
            candidate = native.candidate(stack)
            _provision_candidate(candidate, namespace)
            port = _Port._for_isolated_candidate(candidate)
            if mode == "update":
                owner, _ = _owner(port, namespace)
                self.assertIs(_apply(owner, _draft(namespace), None), Management.APPLIED)
            before = port.load()
            base = _state(port, namespace)
            self._terminate_at(native, mode, cut)

            # Drop the original composition. Fresh admission cannot reuse its review or lease.
            port = _Port._for_isolated_candidate(native.candidate(stack))
            native.snapshot_read_only = True
            state, observed = _state(port, namespace), port.load()
            self.assertEqual(state.revision, base.revision + journal_delta)
            if recovery is Management.TARGET_OBSERVED or journal_delta == 2:
                self.assertIs(observed.status, _Store.OK)
                self.assertNotEqual(observed.revision, before.revision)
                if mode == "update":
                    self.assertEqual(observed.snapshot.records[0].text, _draft(namespace, update=True).text)
                else:
                    self.assertEqual(observed.snapshot.records[0].text, _draft(namespace).candidate.text)
            else:
                self.assertEqual(observed, before)
                self.assertEqual(observed.revision, before.revision)

            owner, host = _owner(port, namespace)
            self.assertIs(owner.reconcile().status, Management.REFUSED)
            host.recovery = lambda operation, operation_id: host.identity
            if recovery is None:
                self.assertIs(owner.reconcile().status, Management.REFUSED)
                self.assertEqual(_state(port, namespace), state)
                if journal_delta == 2:
                    self.assertIs(state.audit.stage, Stage.APPLIED)
            else:
                self.assertIs(state.audit.stage, Stage.INTENT)
                self.assertIs(owner.prepare(_draft(namespace, update=mode == "update"),
                                            expected_snapshot_revision=observed.revision).status,
                              Management.RECONCILIATION_REQUIRED)
                self.assertIs(owner.reconcile().status, recovery)
                terminal = _state(port, namespace)
                self.assertEqual(terminal, state.finish(Stage[recovery.name]))
                self.assertIsNone(terminal.evidence)
                operation = Operation.SAVE if mode == "create" else Operation.CORRECT
                self.assertEqual(set(host.recovery_admissions), {(operation, state.audit.operation_id)})
                self.assertIs(owner.reconcile().status, Management.REFUSED)
                self.assertEqual(_state(port, namespace), terminal)
            after = port.load()
            self.assertEqual(after, observed)
            self.assertEqual(after.revision, observed.revision)

    def test_create_process_termination_at_each_boundary(self):
        for cut, revision, recovery in _CUTS:
            with self.subTest(cut=cut):
                self._assert_cut("create", cut, revision, recovery)

    def test_update_process_termination_at_each_boundary(self):
        for cut, revision, recovery in _CUTS:
            with self.subTest(cut=cut):
                self._assert_cut("update", cut, revision, recovery)

    def test_create_only_provisioning_process_termination_at_each_boundary(self):
        for cut, guard_held, complete in _PROVISION_CUTS:
            with self.subTest(cut=cut), ExitStack() as stack:
                fixture = _NativeTransactionFixture(stack)
                self._terminate_at(fixture, "provision", cut, guard_held=guard_held)
                native = fixture.candidate(stack)
                owner = fixture.owner.namespace
                created = fixture.created.copy()
                with self.assertRaises(_native_journal._CustodyRefused):
                    _provision_candidate(native, owner)
                self.assertEqual(fixture.created, created)

                port = _Port._for_isolated_candidate(native)
                self.assertIs(port.load().status, _Store.MISSING)
                if complete:
                    self.assertEqual(_state(port, owner).revision, 0)
                else:
                    with self.assertRaises(_native_journal._CustodyRefused), port.guard(owner):
                        self.fail("partial custody admitted")

    def test_native_provisioning_requires_current_exact_operation_admission(self):
        with ExitStack() as stack:
            fixture = _NativeTransactionFixture(stack)
            native, other = fixture.candidate(stack), fixture.candidate(stack)
            owner = fixture.owner.namespace
            wrong_owner = "f" * 32 if owner != "f" * 32 else "0" * 32
            with self.assertRaises(_native_journal._CustodyRefused):
                _native_journal._provision(native, owner)
            with self.assertRaises(_native_journal._CustodyRefused):
                _provision_candidate(native, wrong_owner)
            with _native_journal._admit_create_only_provisioning(native, owner) as expired:
                self.assertFalse(fixture.created)
            with _native_journal._admit_create_only_provisioning(native, owner) as current:
                for endpoint, namespace, admission in (
                    (native, owner, expired), (other, owner, current), (native, wrong_owner, current),
                    (_Port(native)._native, owner, current),
                ):
                    with self.assertRaises(_native_journal._CustodyRefused):
                        _native_journal._provision(endpoint, namespace, admission=admission)
                result = Queue()

                def wrong_thread():
                    try:
                        _native_journal._provision(native, owner, admission=current)
                    except _native_journal._CustodyRefused:
                        result.put("refused")

                worker = Thread(target=wrong_thread)
                worker.start()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(result.get_nowait(), "refused")
                self.assertFalse(fixture.created)
                _native_journal._provision(native, owner, admission=current)
                created = fixture.created.copy()
                with self.assertRaises(_native_journal._CustodyRefused):
                    _native_journal._provision(native, owner, admission=current)
                self.assertEqual(fixture.created, created)

    def test_native_stale_revision_and_substituted_root_refuse_before_publication(self):
        with ExitStack() as stack:
            fixture, native, owner, port = self._open(stack)
            fixture.snapshot_read_only = True
            created = fixture.created.copy()
            with port.guard(owner) as turn:
                _, intent, _ = _states(owner)
                encoded = encode_mutation_journal_v1(intent)
                self.assertIs(turn.publish(encoded, expected_revision=1), JournalRejected.CONFLICT)
                self.assertIs(port.create(_changed_snapshot(owner)), _Store.REFUSED)
            wrong_id = bytes([fixture.root_evidence.file_id[0] ^ 1]) + fixture.root_evidence.file_id[1:]
            wrong_root = replace(fixture.root_evidence, file_id=wrong_id)
            changed = _native_journal._IsolatedNative(fixture.fixture_path, native.identity(), wrong_root)
            bad_port = _Port._for_isolated_candidate(changed)
            with self.assertRaises(_native_journal._CustodyRefused), bad_port.guard(owner):
                self.fail("different root file identity entered")
            self.assertIs(bad_port.load().status, _Store.REFUSED)
            self.assertEqual(fixture.created, created)
            self.assertEqual(_state(port, owner).revision, 0)

    def test_native_setup_refuses_snapshot_custody_appearing_after_probe(self):
        with ExitStack() as stack:
            fixture = _NativeTransactionFixture(stack)
            native = fixture.candidate(stack)
            namespace = fixture.owner.namespace
            port = _Port._for_isolated_candidate(native)
            target = port._probe_setup(namespace)
            self.assertIsNotNone(target)
            self.assertFalse(fixture.created)
            # Simulate preexisting snapshot-only custody in the scratch root.
            self.assertIs(_fs._operate(native, _changed_snapshot(namespace), create=True).status,
                          _Store.OK)
            created = fixture.created.copy()
            with self.assertRaises(_native_journal._CustodyRefused):
                port._probe_setup(namespace)
            with self.assertRaises(_native_journal._CustodyRefused):
                port._provision_setup(namespace, target)
            self.assertEqual(fixture.created, created)
            self.assertTrue(all(scope == _fs._DIRECTORY for scope, _ in created))

    def test_native_intent_reopen_failure_never_acknowledges_or_enters_snapshot(self):
        with ExitStack() as stack:
            fixture, _, namespace, port = self._open(stack)
            owner, host = _owner(port, namespace)
            fixture.journal_destination_read = False
            fixture.fail_journal_reopen = fixture.snapshot_read_only = True
            self.assertIs(_apply(owner, _draft(namespace), None), Management.RECONCILIATION_REQUIRED)
            self.assertTrue(fixture.journal_destination_read)
            fixture.fail_journal_reopen = False
            self.assertIs(_state(port, namespace).audit.stage, Stage.INTENT)
            self.assertIs(port.load().status, _Store.MISSING)
            host.recovery = lambda operation, operation_id: host.identity
            self.assertIs(owner.reconcile().status, Management.PRIOR_OBSERVED)

    def test_native_terminal_requires_fresh_successful_snapshot_readback(self):
        with ExitStack() as stack:
            fixture, _, namespace, port = self._open(stack)
            initial, intent, _ = _states(namespace)
            target = _changed_snapshot(namespace)
            with port.guard(namespace) as turn:
                audit = intent.audit
                intent = initial.claim(audit, MutationEvidenceV1(
                    None, turn.commitment(audit, prior_revision=None, snapshot=MemoryStorageSnapshotV1(namespace)),
                    turn.commitment(audit, prior_revision=None, snapshot=target),
                ))
                encoded = encode_mutation_journal_v1(intent)
                self.assertEqual(turn.publish(encoded, expected_revision=0), JournalDurableAckV1(encoded))
                self.assertIs(port.load().status, _Store.MISSING)
                self.assertIs(port.create(target), _Store.OK)
                self.assertIs(port.load().status, _Store.OK)
                terminal = encode_mutation_journal_v1(intent.finish(Stage.APPLIED))
                fixture.fail_snapshot_read = True
                self.assertIs(turn.publish(terminal, expected_revision=1), JournalRejected.REFUSED)
                self.assertEqual(turn.load(), encoded)
                fixture.fail_snapshot_read = False
                self.assertIs(turn.publish(terminal, expected_revision=1), JournalRejected.REFUSED)
                self.assertIs(port.load().status, _Store.OK)
                self.assertEqual(turn.publish(terminal, expected_revision=1), JournalDurableAckV1(terminal))

    def test_native_effect_port_stays_disabled_without_fixture_ack(self):
        with ExitStack() as stack:
            native = _NativeTransactionFixture(stack)
            namespace = native.owner.namespace
            candidate = native.candidate(stack)
            _provision_candidate(candidate, namespace)
            port = _Port(candidate)
            owner, _ = _owner(port, namespace)
            native.snapshot_read_only = True
            self.assertIs(_apply(owner, _draft(namespace), None), Management.REFUSED)
            self.assertIs(port.load().status, _Store.MISSING)
            self.assertEqual(_state(port, namespace).revision, 0)
