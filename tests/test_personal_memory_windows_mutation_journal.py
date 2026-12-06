"""Journal custody tests using synthetic data and a separate opt-in NTFS fixture."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import hmac
from itertools import count
import os
from queue import Queue
import re
import subprocess
import sys
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from nayeon.memory import windows_mutation_journal as journal
from nayeon.memory.mutation_journal import (
    JournalBusy,
    JournalRejected,
    MutationEvidenceV1,
    MutationKind,
    MutationStage,
    decode_mutation_journal_v1,
    encode_mutation_journal_v1,
    snapshot_commitment_v1,
)
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1
from tests.test_personal_memory_windows_journal_protection import _NATIVE, _states
from tests.test_personal_memory_windows_snapshot_protection import _FakeDpapi, _resolved
from tests.test_personal_memory_windows_snapshot_store import _Fixture, _OWNER, _PROFILE, _changed_snapshot


_fs = journal._fs
_DIR = _PROFILE + "\\" + journal._DIRECTORY
_PATHS = tuple(_DIR + "\\" + name for name in journal._SLOTS)
_KEY_PATH = _DIR + "\\" + journal._KEY
_LOCK_PATH = _DIR + "\\" + journal._WRITER
_STATUS = _fs.WindowsSnapshotStoreStatus
_FIXTURE_BASE_ENV = "NAYEON_MEMORY_NATIVE_FIXTURE_BASE"


def _fixture_base():
    folder = os.environ.get(_FIXTURE_BASE_ENV)
    try:
        if re.fullmatch(r"\.nayeon-memory-native-fixtures-[0-9a-f]{32}", _fs._profile_parts(folder)[-1]):
            return folder
    except _fs._Refused:
        pass
    raise AssertionError(f"{_FIXTURE_BASE_ENV} must name an isolated NTFS scratch directory")


class _JournalFilesystem(_Fixture):
    def __init__(self):
        super().__init__()
        self.fail_after_rename = False

    def publish_new(self, handle, parent, name):
        super().publish_new(handle, parent, name)
        if self.fail_after_rename:
            raise _fs._Refused(_STATUS.UNVERIFIED)

    def mark_for_deletion(self, handle):
        node = self.handles[handle]
        if node.path not in _PATHS:
            return super().mark_for_deletion(handle)
        assert handle in self.delete_handles and self.writer in self.handles
        assert self.nodes[node.path] is node
        self.effects.append(("retire", node.path))
        if self.retire_hook:
            self.retire_hook()
        del self.nodes[node.path]


def _provision_synthetic(filesystem, owner):
    native = object.__new__(journal._IsolatedNative)
    native._provisioning = None
    for name in ("identity", "known_folder", "open_root", "require_volume", "open_child", "inspect",
                 "close", "read", "write_and_flush", "publish_new", "mark_for_deletion"):
        setattr(native, name, getattr(filesystem, name))
    with journal._admit_create_only_provisioning(native, owner) as admission:
        journal._provision(native, owner, admission=admission)


class WindowsMutationJournalTests(unittest.TestCase):
    def setUp(self):
        self.fs = _JournalFilesystem()
        self.addCleanup(self.assertFalse, self.fs.handles)
        self.owner = _OWNER.namespace
        self.initial, self.intent, self.terminal = _states(self.owner)
        self.fake = _FakeDpapi()
        self.enterContext(patch.object(journal._protection.sys, "platform", "win32"))
        dpapi = journal._protection._dpapi
        self.enterContext(patch.object(dpapi, "resolve_current_windows_memory_owner_v1",
                                       side_effect=lambda: _resolved(self.fs.identity_now.namespace)))
        self.enterContext(patch.object(dpapi, "_WindowsDpapi", return_value=self.fake))
        draws = count(1)
        self.enterContext(patch.object(journal._protection, "urandom",
                                       side_effect=lambda size: next(draws).to_bytes(size, "little")))

    def _guard(self, owner=None):
        return journal._Guard(self.fs, self.owner if owner is None else owner)

    def _provision(self):
        _provision_synthetic(self.fs, self.owner)

    def _advance(self, turn, state, expected):
        return turn._publish_verified(encode_mutation_journal_v1(state), expected_revision=expected)

    def _assert_state(self, turn, state):
        self.assertTrue(turn.load() == encode_mutation_journal_v1(state))

    def test_missing_and_partially_provisioned_state_never_initialize_on_entry(self):
        with self.assertRaises(journal._CustodyRefused), self._guard():
            self.fail("missing directory admitted")
        self.assertFalse(self.fs.effects)
        self.fs.write_hook = lambda node: setattr(node, "content", b"")
        with self.assertRaises(journal._CustodyRefused):
            self._provision()
        self.fs.write_hook = None
        effects = len(self.fs.effects)
        with self.assertRaises(journal._CustodyRefused), self._guard():
            self.fail("partial provisioning admitted")
        with self.assertRaises(journal._CustodyRefused):
            self._provision()
        self.assertEqual(len(self.fs.effects), effects)

    def test_default_native_adapter_refuses_before_owner_or_profile_access(self):
        native = object.__new__(_fs._WindowsNative)
        with patch.object(native, "identity") as identity, patch.object(native, "known_folder") as profile:
            with self.assertRaises(journal._CustodyRefused), journal._Guard(native, self.owner):
                self.fail("unadapted native guard admitted")
            with self.assertRaises(journal._CustodyRefused):
                journal._provision(native, self.owner)
            identity.assert_not_called()
            profile.assert_not_called()

    def test_missing_slots_with_authentic_key_and_guard_require_controlled_recovery(self):
        self._provision()
        del self.fs.nodes[_PATHS[0]]
        effects = len(self.fs.effects)
        with self.assertRaises(journal._CustodyRefused), self._guard():
            self.fail("missing slots admitted")
        with self.assertRaises(journal._CustodyRefused):
            self._provision()
        self.assertEqual(len(self.fs.effects), effects)

    def test_controlled_provisioning_has_distinct_protected_key_and_stable_commitment(self):
        self._provision()
        expected = snapshot_commitment_v1((1).to_bytes(32, "little"), owner_namespace=self.owner,
                                          audit=self.intent.audit, prior_revision=None,
                                          snapshot=_changed_snapshot(self.owner))
        for _ in range(2):
            with self._guard() as turn:
                self._assert_state(turn, self.initial)
                observed = turn.commitment(self.intent.audit, prior_revision=None,
                                           snapshot=_changed_snapshot(self.owner))
                self.assertTrue(observed == expected)
        key, state = self.fs.nodes[_KEY_PATH].content, self.fs.nodes[_PATHS[0]].content
        self.assertTrue(key != state and b"NYMEMJNL" not in state and (1).to_bytes(32, "little") not in key)
        self.assertLessEqual(max(self.fs.read_limits), journal._LIMIT + 1)
        self.assertFalse(any(_fs._DIRECTORY in event[1:] for event in self.fs.events))

    def test_unqualified_port_refuses_before_write_or_ack(self):
        self._provision()
        with self._guard() as turn:
            effects = len(self.fs.effects)
            self.assertIs(turn.publish(encode_mutation_journal_v1(self.intent), expected_revision=0),
                          JournalRejected.REFUSED)
            self.assertEqual(len(self.fs.effects), effects)
            self._assert_state(turn, self.initial)

    def test_exact_revision_and_legal_transitions_across_turns(self):
        self._provision()
        with self._guard() as turn:
            effects = len(self.fs.effects)
            self.assertIs(self._advance(turn, self.intent, False), JournalRejected.REFUSED)
            self.assertIs(self._advance(turn, self.intent, 1), JournalRejected.CONFLICT)
            self.assertIs(self._advance(turn, self.terminal, 0), JournalRejected.REFUSED)
            self.assertIs(turn._publish_verified(b"bad", expected_revision=0), JournalRejected.REFUSED)
            self.assertEqual(len(self.fs.effects), effects)
            self.assertIsNone(self._advance(turn, self.intent, 0))
        with self._guard() as turn:
            effects = len(self.fs.effects)
            for audit in (replace(self.terminal.audit, operation=MutationKind.CLEAR),
                          replace(self.terminal.audit, operation_id="ef" * 16)):
                self.assertIs(self._advance(turn, replace(self.terminal, audit=audit), 1), JournalRejected.REFUSED)
            self.assertEqual(len(self.fs.effects), effects)
            self.assertIsNone(self._advance(turn, self.terminal, 1))
            repeated = replace(self.intent, revision=3)
            self.assertIs(self._advance(turn, repeated, 2), JournalRejected.REFUSED)
            self._assert_state(turn, self.terminal)
        self.assertEqual([e for e in self.fs.effects if e[0] == "retire"], [("retire", _PATHS[0])])

    def test_competing_guard_stays_busy_through_effect_readback_and_release(self):
        self._provision()
        scope = self._guard()
        with scope as turn, ThreadPoolExecutor(max_workers=1) as executor:
            self.assertIsNone(self._advance(turn, self.intent, 0))
            with self.assertRaises(journal._CustodyRefused):
                executor.submit(turn.load).result()
            with self.assertRaises(journal._CustodyRefused):
                executor.submit(scope.__exit__, None, None, None).result()
            for stage in ("effect", "readback"):
                with self.subTest(stage=stage), self.assertRaises(JournalBusy), self._guard():
                    self.fail("competitor entered a live turn")
                self._assert_state(turn, self.intent)
        with self.assertRaises(journal._CustodyRefused):
            turn.load()
        with self._guard() as next_turn:
            self.assertIs(self._advance(next_turn, self.intent, 0), JournalRejected.CONFLICT)

    def test_wrong_owner_or_changed_exact_sid_refuses_and_releases(self):
        with self.assertRaises(journal._CustodyRefused), self._guard("ee" * 16):
            self.fail("wrong owner admitted")
        self.assertFalse(self.fs.events)
        self._provision()
        with self._guard() as turn:
            self.fs.identity_now = replace(_OWNER, sid=b"foreign synthetic SID")
            try:
                with self.assertRaises(journal._CustodyRefused):
                    turn.load()
            finally:
                self.fs.identity_now = _OWNER

    def test_private_identity_and_bounds_checked_before_reading_untrusted_files(self):
        self._provision()
        for target, attributes in (
            (_DIR, {"secure": False}), (_LOCK_PATH, {"reparse": True}),
            (_KEY_PATH, {"links": 2}), (_KEY_PATH, {"size_override": journal._LIMIT + 1}),
            (_PATHS[0], {"volume": 1234}), (_PATHS[0], {"size_override": journal._LIMIT + 1}),
        ):
            with self.subTest(target=target, attributes=attributes):
                node = self.fs.nodes[target]
                self.fs.nodes[target] = replace(node, **attributes)
                try:
                    with self.assertRaises(journal._CustodyRefused), self._guard():
                        self.fail("invalid file admitted")
                finally:
                    self.fs.nodes[target] = node
        self.assertLessEqual(max(self.fs.read_limits), journal._LIMIT + 1)

    def test_copied_key_slot_or_guard_cannot_rebind_existing_custody(self):
        self._provision()
        for path in (_KEY_PATH, _PATHS[0], _LOCK_PATH):
            with self.subTest(path=path):
                old = self.fs.nodes[path]
                self.fs.add(path, content=old.content)
                try:
                    with self.assertRaises(journal._CustodyRefused), self._guard():
                        self.fail("substituted file admitted")
                finally:
                    self.fs.nodes[path] = old

    def test_bad_companion_even_if_authenticated_blocks_load_and_retirement(self):
        self._provision()
        with self._guard() as turn:
            self.assertIsNone(self._advance(turn, self.intent, 0))
            custody = turn._custody
            leaf = journal._SLOTS[1]
            handle = custody.open(leaf)
            try:
                context = turn._context(custody.inspect(handle, leaf))
            finally:
                self.fs.close(handle)
        node = self.fs.nodes[_PATHS[1]]
        damaged = node.content[:-1] + bytes([node.content[-1] ^ 1])
        unlinked = journal._protection._protect_state(encode_mutation_journal_v1(self.intent), b"x" * 32,
                                                      owner=self.owner, context=context)
        effects = len(self.fs.effects)
        for envelope in (damaged, unlinked):
            node.content = envelope
            with self.assertRaises(journal._CustodyRefused), self._guard():
                self.fail("ambiguous pair admitted")
        self.assertEqual(len(self.fs.effects), effects)

    def test_interrupted_stage_after_retirement_preserves_latest_and_allows_retry(self):
        self._provision()
        with self._guard() as turn:
            self.assertIsNone(self._advance(turn, self.intent, 0))
            self.fs.write_hook = lambda node: setattr(node, "content", node.content[:-1])
            with self.assertRaises(journal._CustodyRefused):
                self._advance(turn, self.terminal, 1)
            with self.assertRaises(journal._CustodyRefused):
                turn.load()
        self.assertNotIn(_PATHS[0], self.fs.nodes)
        self.assertFalse(any("\\.pending-" in path for path in self.fs.nodes))
        self.fs.write_hook = None
        with self._guard() as turn:
            self._assert_state(turn, self.intent)
            self.assertIsNone(self._advance(turn, self.terminal, 1))
            self._assert_state(turn, self.terminal)

    def test_unknown_publication_preserves_both_slots_and_recovers_exact_outcome(self):
        self._provision()
        self.fs.fail_after_rename = True
        with self._guard() as turn:
            with self.assertRaises(journal._CustodyRefused):
                self._advance(turn, self.intent, 0)
        self.assertTrue(all(path in self.fs.nodes for path in _PATHS))
        self.assertFalse(any(effect[0] in ("discard", "retire") for effect in self.fs.effects))
        self.fs.fail_after_rename = False
        with self._guard() as turn:
            self._assert_state(turn, self.intent)
            self.assertIsNone(self._advance(turn, self.terminal, 1))

    def test_abandoned_stage_is_neither_visible_state_nor_cleanup_authority(self):
        self._provision()
        abandoned = _DIR + "\\.pending-" + "99" * 16 + ".dpapi"
        orphan = self.fs.add(abandoned, content=b"synthetic interrupted stage")
        with self._guard() as turn:
            self._assert_state(turn, self.initial)
            self.assertIsNone(self._advance(turn, self.intent, 0))
        self.assertIs(self.fs.nodes[abandoned], orphan)
        self.assertFalse(any(effect[:2] == ("discard", abandoned) for effect in self.fs.effects))

    def test_release_failure_withholds_local_success_and_preserves_pair(self):
        self._provision()
        with self._guard() as turn:
            self.fs.fail_close_path = _PATHS[1]
            with self.assertRaises(journal._CustodyRefused):
                self._advance(turn, self.intent, 0)
        self.fs.fail_close_path = None
        self.assertTrue(all(path in self.fs.nodes for path in _PATHS))
        with self._guard() as turn:
            self._assert_state(turn, self.intent)

    def test_no_replace_refusal_leaves_competing_occupant_and_current_intact(self):
        self._provision()
        output = b"synthetic competing occupant"
        self.fs.publish_hook = lambda node, dest: self.fs.add(dest, content=output)
        with self._guard() as turn:
            with self.assertRaises(journal._CustodyRefused):
                self._advance(turn, self.intent, 0)
        self.assertIn(_PATHS[0], self.fs.nodes)
        self.assertTrue(self.fs.nodes[_PATHS[1]].content == output)
        self.assertFalse(any("\\.pending-" in path for path in self.fs.nodes))

    def test_snapshot_body_exception_propagates_and_releases_guard(self):
        self._provision()
        error = OSError("synthetic snapshot body failure")
        with self.assertRaises(OSError) as caught, self._guard():
            raise error
        self.assertIs(caught.exception, error)
        with self._guard() as turn:
            self._assert_state(turn, self.initial)


class _NativeJournalFixture(_fs._WindowsNative):
    """Track exact creations for handle-bound cleanup under one private test root."""

    def __init__(self, stack):
        super().__init__()
        self.fixture_path = None
        self.fixture_base = _fixture_base()
        self.created = {}
        self.fail_readback = False
        self.owner = self.identity()
        profile, path, self.volume = _fs._profile(self, stack, self.owner)
        self.leaf = ".nayeon-journal-test-" + uuid4().hex
        path += "\\" + self.leaf
        root = self.open_child(profile, self.leaf, directory=True, create=self.owner)
        try:
            evidence = self._inspect_owned(root, path, directory=True)
            stack.callback(self._cleanup, profile, path, evidence)
        finally:
            self.close(root)
        self.root_evidence = evidence
        self.fixture_path = path

    def known_folder(self):
        return self.fixture_base if self.fixture_path is None else self.fixture_path

    def candidate(self, stack):
        native = journal._IsolatedNative(self.fixture_path, self.owner, self.root_evidence)
        # Forward only these Win32 calls through the handle tracking used for
        # fixture cleanup and native cutpoints. The candidate authenticates
        # and acknowledges publication itself.
        for name in ("open_child", "close", "publish_new", "write_and_flush"):
            stack.enter_context(patch.object(native, name, getattr(self, name)))
        return native

    def _inspect_owned(self, handle, path, *, directory=False):
        _fs._same_identity(self, self.owner)
        return _fs._inspect_child(self, handle, path, self.owner, self.volume, directory=directory)

    def open_child(self, parent, name, **kwargs):
        if self.fail_readback and kwargs.get("verify_publication"):
            raise _fs._Refused(_STATUS.UNVERIFIED)
        handle = super().open_child(parent, name, **kwargs)
        if self.fixture_path is not None and kwargs.get("create") is not None:
            directory = kwargs.get("directory", False)
            path = self.fixture_path + "\\" + journal._DIRECTORY
            if not directory:
                path += "\\" + name
            try:
                self.created[name] = self._inspect_owned(handle, path, directory=directory)
            except BaseException:
                self.close(handle)
                raise
        return handle

    def _with_delete(self, parent, name, *, directory=False):
        return self._open_child(parent, name, directory, True, None, False, False, delete_access=True)

    def _matches(self, handle, path, allowed, *, directory=False):
        evidence = self._inspect_owned(handle, path, directory=directory)
        if not any((evidence.volume, evidence.file_id) == (old.volume, old.file_id) for old in allowed):
            raise _fs._Refused()

    def _cleanup(self, profile, path, evidence):
        root = self._with_delete(profile, self.leaf, directory=True)
        if root is None:
            raise _fs._Refused()
        try:
            self._matches(root, path, (evidence,), directory=True)
            if journal._DIRECTORY in self.created:
                self._cleanup_journal(root, path + "\\" + journal._DIRECTORY)
            self.mark_for_deletion(root)
        finally:
            self.close(root)
        remaining = self.open_child(profile, self.leaf, directory=True, optional=True)
        if remaining is not None:
            self.close(remaining)
            raise _fs._Refused(_STATUS.UNVERIFIED)

    def _cleanup_journal(self, root, path):
        parent = self._with_delete(root, journal._DIRECTORY, directory=True)
        if parent is None:
            raise _fs._Refused()
        try:
            self._matches(parent, path, (self.created[journal._DIRECTORY],), directory=True)
            stages = tuple(evidence for name, evidence in self.created.items() if name.startswith(".pending-"))
            for name, evidence in self.created.items():
                if name != journal._DIRECTORY:
                    self._cleanup_leaf(parent, path, name, (evidence,))
            for name in journal._SLOTS:
                self._cleanup_leaf(parent, path, name, stages)
            self.mark_for_deletion(parent)
        finally:
            self.close(parent)

    def _cleanup_leaf(self, parent, path, name, allowed):
        handle = self._with_delete(parent, name)
        if handle is not None:
            try:
                self._matches(handle, path + "\\" + name, allowed)
                self.mark_for_deletion(handle)
            finally:
                self.close(handle)


def _hold_native_fixture(leaf):
    if not _NATIVE or not re.fullmatch(r"\.nayeon-journal-test-[0-9a-f]{32}", leaf):
        raise journal._CustodyRefused()

    class _FixtureReader(_fs._WindowsNative):
        def known_folder(self):
            return _fixture_base() + "\\" + leaf

    native = _FixtureReader()
    owner = native.identity().namespace
    with journal._Guard(native, owner) as turn:
        state = decode_mutation_journal_v1(turn.load(), owner_namespace=owner)
        if state.revision != 1 or state.audit is None or state.evidence is None:
            raise journal._CustodyRefused()
        observed = turn.commitment(state.audit, prior_revision=None, snapshot=MemoryStorageSnapshotV1(owner))
        if not hmac.compare_digest(observed, state.evidence.prior_commitment):
            raise journal._CustodyRefused()
        print("guard held", flush=True)
        sys.stdin.buffer.read(1)  # A synchronous fixture effect/readback boundary.


@unittest.skipUnless(_NATIVE, "requires opt-in isolated Windows NTFS journal fixture")
class NativeWindowsMutationJournalFixtureTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.fixture = _NativeJournalFixture(stack)
        self.owner = self.fixture.owner.namespace
        self.initial, self.intent, self.terminal = _states(self.owner)
        self.native = self.fixture.candidate(stack)
        with journal._admit_create_only_provisioning(self.native, self.owner) as admission:
            journal._provision(self.native, self.owner, admission=admission)

    def _guard(self):
        return journal._Guard(self.native, self.owner)

    def _publish(self, turn, state, expected):
        return turn._publish_verified(encode_mutation_journal_v1(state), expected_revision=expected)

    def test_native_readback_failure_preserves_both_slots_and_recovers(self):
        with self._guard() as turn:
            self.assertTrue(turn.load() == encode_mutation_journal_v1(self.initial))
            self.fixture.fail_readback = True
            with self.assertRaises(journal._CustodyRefused):
                self._publish(turn, self.intent, 0)
        self.fixture.fail_readback = False
        with self._guard() as turn:
            self.assertTrue(turn.load() == encode_mutation_journal_v1(self.intent))
            self.assertIsNone(self._publish(turn, self.terminal, 1))
            self.assertTrue(turn.load() == encode_mutation_journal_v1(self.terminal))

    def test_native_cross_process_exclusion_and_abandoned_guard_recovery(self):
        prior = MemoryStorageSnapshotV1(self.owner)
        audit = self.intent.audit
        with self._guard() as turn:
            intent = self.initial.claim(audit, MutationEvidenceV1(
                None, turn.commitment(audit, prior_revision=None, snapshot=prior),
                turn.commitment(audit, prior_revision=None, snapshot=_changed_snapshot(self.owner)),
            ))
            self.assertIsNone(self._publish(turn, intent, 0))
        code = ("from tests.test_personal_memory_windows_mutation_journal import _hold_native_fixture; "
                "import sys; _hold_native_fixture(sys.argv[1])")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        with subprocess.Popen([sys.executable, "-B", "-c", code, self.fixture.leaf],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as child:
            ready = Queue()
            reader = Thread(target=lambda: ready.put(child.stdout.readline()), daemon=True)
            reader.start()
            try:
                self.assertEqual(ready.get(timeout=20).strip(), b"guard held")
                with self.assertRaises(JournalBusy), self._guard():
                    self.fail("second process entered during the fixture effect")
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)
                reader.join(timeout=5)
        with self._guard() as turn:
            self.assertTrue(turn.load() == encode_mutation_journal_v1(intent))
            observed = turn.commitment(audit, prior_revision=None, snapshot=prior)
            self.assertTrue(hmac.compare_digest(observed, intent.evidence.prior_commitment))
            self.assertIsNone(self._publish(turn, intent.finish(MutationStage.PRIOR_OBSERVED), 1))
