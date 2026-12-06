"""Isolated filesystem models and native ABI oracles. All data is synthetic."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
from dataclasses import dataclass
import hashlib
import os
import struct
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from nayeon.memory import windows_snapshot_store as store
from nayeon.memory.contracts import DurableMemoryRecordV1, Sensitivity, SourceKind
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1
from nayeon.memory.windows_snapshot_protection import (
    WindowsSnapshotProtectionStatus as Protection,
    WindowsSnapshotProtectResultV1,
    WindowsSnapshotUnprotectResultV1,
)


Status = store.WindowsSnapshotStoreStatus
_ROOT = "C:\\"
_USERS = _ROOT + "Users"
_PROFILE = _USERS + "\\Fixture"
_PRIVATE = _PROFILE + "\\" + store._DIRECTORY
_DESTINATION = _PRIVATE + "\\" + store._LEAF
_ALTERNATE = _PRIVATE + "\\" + store._ALTERNATE
_SID = bytes.fromhex("010400000000000515000000010000000200000003000000")
_OTHER_SID = bytes.fromhex("010400000000000515000000010000000200000004000000")
_OWNER = store._Identity(_SID, hashlib.sha256(store._NAMESPACE_DOMAIN + _SID).digest()[:16].hex())
_DRAFT = MemoryStorageSnapshotV1(_OWNER.namespace)
_CIPHERTEXT = b"synthetic sealed bytes\x00\xfd"
_OLDER_CIPHERTEXT = b"older synthetic sealed bytes"
_WRITER_PATH = _PRIVATE + "\\" + store._WRITER


def _changed_snapshot(namespace):
    record = DurableMemoryRecordV1(
        1, "1" * 32, namespace, "Synthetic fixture record", SourceKind.EXPLICIT_USER,
        "human-save", Sensitivity.ORDINARY, 10, 11, 12, None, 1,
    )
    return MemoryStorageSnapshotV1(namespace, (record,))


@dataclass
class _Node:
    path: str
    identifier: int
    directory: bool
    content: bytes = b""
    reparse: bool = False
    secure: bool = True
    links: int = 1
    volume: int = 44
    size_override: int | None = None


class _Fixture:
    """Each fixture owns its own handles and namespace entirely in memory."""

    def __init__(self):
        self.nodes = {}
        self.handles = {}
        self.next_handle = 100
        self.next_node = 0
        self.writer = None
        self.delete_handles = set()
        self.effects = []
        self.read_limits = []
        self.events = []
        self.identity_now = _OWNER
        self.folder = _PROFILE
        self.local_ntfs = True
        self.publish_hook = None
        self.write_hook = None
        self.discard_hook = None
        self.retire_hook = None
        self.fail_final_open = False
        self.fail_close_path = None
        for path in (_ROOT, _USERS, _PROFILE):
            self.add(path, directory=True)

    def add(self, path, *, directory=False, content=b""):
        self.next_node += 1
        node = _Node(path, self.next_node, directory, content)
        self.nodes[path] = node
        return node

    def identity(self):
        return self.identity_now

    def known_folder(self):
        return self.folder

    def _handle(self, node):
        self.next_handle += 1
        self.handles[self.next_handle] = node
        return self.next_handle

    def open_root(self, root):
        self.events.append(("open_root", root))
        return self._handle(self.nodes[root])

    def require_volume(self, handle):
        if self.handles[handle] is not self.nodes[_ROOT] or not self.local_ntfs:
            raise store._Refused()

    def open_child(self, parent, name, *, directory=False, optional=False, create=None,
                   verify_publication=False, add_file=False, exclusive=False,
                   delete_access=False, verify_prior=False):
        pinned = self.handles[parent]
        path = pinned.path.rstrip("\\") + "\\" + name
        self.events.append(("open_relative", pinned.path, name, verify_publication))
        if verify_publication and self.fail_final_open:
            raise store._Refused(Status.MISSING)
        node = self.nodes.get(path)
        existing = [handle for handle, opened in self.handles.items() if opened is node]
        if exclusive:
            assert name == store._WRITER
        if ((exclusive and existing) or self.writer in existing
                or (delete_access and existing)
                or (not (verify_prior or verify_publication)
                    and self.delete_handles.intersection(existing))):
            raise store._Refused(Status.BUSY)
        if create is not None:
            if create != self.identity_now or not pinned.secure:
                raise store._Refused()
            if node is not None:
                raise store._Refused(Status.CONFLICT)
            node = self.add(path, directory=directory)
            self.effects.append(("create", path))
        if node is None:
            if optional:
                return None
            raise store._Refused()
        handle = self._handle(node)
        if exclusive:
            self.writer = handle
        if delete_access:
            self.delete_handles.add(handle)
        return handle

    def close(self, handle):
        node = self.handles.pop(handle)
        self.delete_handles.discard(handle)
        if handle == self.writer:
            self.writer = None
        if node.path == self.fail_close_path:
            raise store._Refused(Status.UNVERIFIED)

    def inspect(self, handle, path, identity, *, directory=False, policy="private"):
        node = self.handles[handle]
        if (identity != _OWNER or node.path != path or node.directory != directory
                or node.reparse or not node.secure or (not directory and node.links != 1)):
            raise store._Refused()
        size = len(node.content) if node.size_override is None else node.size_override
        return store._Evidence(node.volume, node.identifier.to_bytes(16, "little"), size)

    def read(self, handle, limit):
        self.read_limits.append(limit)
        return self.handles[handle].content[:limit]

    def write_and_flush(self, handle, envelope):
        node = self.handles[handle]
        self.effects.append(("write", node.path, envelope))
        node.content = envelope
        if self.write_hook:
            self.write_hook(node)

    def publish_new(self, handle, parent, name):
        node, directory = self.handles[handle], self.handles[parent]
        dest = directory.path + "\\" + name
        assert self.writer in self.handles
        if self.delete_handles:
            assert len(self.delete_handles) == 1
            prior = self.handles[next(iter(self.delete_handles))]
            assert prior.path != dest and self.nodes[prior.path] is prior
        self.events.append(("rename_attempt", node.path, dest))
        if self.publish_hook:
            self.publish_hook(node, dest)
        if dest in self.nodes:
            raise store._PublicationRejected(Status.CONFLICT)
        del self.nodes[node.path]
        node.path = dest
        self.nodes[dest] = node
        self.effects.append(("publish", dest))

    def mark_for_deletion(self, handle):
        node = self.handles[handle]
        assert self.nodes[node.path] is node
        if "\\.pending-" in node.path:
            self.effects.append(("discard", node.path))
            if self.discard_hook:
                self.discard_hook()
        else:
            assert handle in self.delete_handles
            assert self.writer in self.handles
            assert node.path in (_DESTINATION, _ALTERNATE)
            self.effects.append(("retire", node.path))
            if self.retire_hook:
                self.retire_hook()
        del self.nodes[node.path]


class WindowsSnapshotStoreTests(unittest.TestCase):
    def setUp(self):
        self.fs = _Fixture()
        self.addCleanup(self.assertFalse, self.fs.handles)
        self.protect = self.enterContext(patch.object(store, "protect_windows_memory_snapshot_v1"))
        self.unprotect = self.enterContext(patch.object(store, "unprotect_windows_memory_snapshot_v1"))
        self.protect.return_value = WindowsSnapshotProtectResultV1(Protection.OK, _CIPHERTEXT)
        self.unprotect.side_effect = self._unprotect

    @staticmethod
    def _unprotect(envelope):
        if envelope in (_CIPHERTEXT, _OLDER_CIPHERTEXT):
            return WindowsSnapshotUnprotectResultV1(Protection.OK, _DRAFT)
        return WindowsSnapshotUnprotectResultV1(Protection.INVALID_ENVELOPE)

    def _load(self):
        return store._operate(self.fs)

    def _create(self, draft=_DRAFT):
        return store._operate(self.fs, draft, create=True).status

    def _existing(self, content=_OLDER_CIPHERTEXT):
        self.fs.add(_PRIVATE, directory=True)
        return self.fs.add(_DESTINATION, content=content)

    def _pending(self):
        return [path for path in self.fs.nodes if "\\.pending-" in path]

    def test_create_and_load_use_fixed_relative_names_and_only_write_envelope(self):
        self.assertIs(self._create(), Status.OK)
        self.assertEqual(self.fs.nodes[_DESTINATION].content, _CIPHERTEXT)
        self.assertEqual([effect[2] for effect in self.fs.effects if effect[0] == "write"], [_CIPHERTEXT])
        self.assertIn(("open_relative", _PRIVATE, store._LEAF, True), self.fs.events)
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._load(), store.WindowsSnapshotLoadResultV1(Status.OK, _DRAFT))
        self.protect.assert_called_once_with(_DRAFT)
        self.assertEqual(self.unprotect.call_count, 2)
        self.assertEqual(self.fs.read_limits, [len(_CIPHERTEXT) + 1] * 3)

    def test_missing_directory_and_leaf_are_read_only(self):
        self.assertIs(self._load().status, Status.MISSING)
        self.fs.add(_PRIVATE, directory=True)
        self.assertIs(self._load().status, Status.MISSING)
        self.assertEqual(self.fs.effects, [])
        self.unprotect.assert_not_called()

    def test_existing_snapshot_is_never_replaced(self):
        original = self._existing()
        self.assertIs(self._create(), Status.CONFLICT)
        self.assertIs(self.fs.nodes[_DESTINATION], original)
        self.assertEqual(original.content, _OLDER_CIPHERTEXT)
        self.assertEqual(self.fs.effects, [])

    def test_invalid_snapshot_and_wrong_namespace_do_not_open_filesystem(self):
        for invalid in (None, _CIPHERTEXT, MemoryStorageSnapshotV1("1" * 32)):
            with self.subTest(invalid=type(invalid)):
                self.assertIs(self._create(invalid), Status.REFUSED)
        self.assertEqual(self.fs.events, [])
        self.protect.assert_not_called()

    def test_invalid_protection_output_causes_no_directory_creation(self):
        self.protect.return_value = WindowsSnapshotProtectResultV1(Protection.OK, b"plaintext")
        self.assertIs(self._create(), Status.REFUSED)
        self.assertEqual(self.fs.events, [])

    def test_load_distinguishes_proven_corruption_from_dpapi_refusal(self):
        self._existing(b"bad envelope")
        self.assertIs(self._load().status, Status.CORRUPT)
        self.unprotect.side_effect = None
        self.unprotect.return_value = WindowsSnapshotUnprotectResultV1(Protection.NATIVE_FAILURE)
        result = self._load()
        self.assertIs(result.status, Status.REFUSED)
        self.assertIsNone(result.snapshot)
        self.assertEqual(self.fs.effects, [])

    def test_size_bound_checked_before_read_or_decryption(self):
        existing = self._existing()
        for size in (0, store._SLOT_LIMIT + 1):
            existing.size_override = size
            self.assertIs(self._load().status, Status.CORRUPT)
        self.assertEqual(self.fs.read_limits, [])
        self.unprotect.assert_not_called()

    def test_short_or_grown_read_refused_before_decryption(self):
        existing = self._existing()
        for size in (len(existing.content) - 1, len(existing.content) + 1):
            existing.size_override = size
            self.assertIs(self._load().status, Status.REFUSED)
        self.unprotect.assert_not_called()

    def test_hardlinked_reparse_insecure_and_cross_volume_leaf_refused(self):
        node = self._existing()
        for field, unsafe in (("links", 2), ("reparse", True), ("secure", False), ("volume", 45)):
            with self.subTest(field=field):
                prior = getattr(node, field)
                setattr(node, field, unsafe)
                self.assertIs(self._load().status, Status.REFUSED)
                self.assertIs(self._create(), Status.REFUSED)
                setattr(node, field, prior)
        self.assertEqual(self.fs.read_limits, [])
        self.assertEqual(self.fs.effects, [])

    def test_unsafe_ancestor_or_private_directory_refused_before_leaf_open(self):
        self._existing()
        for path in (_ROOT, _USERS, _PROFILE, _PRIVATE):
            with self.subTest(path=path):
                self.fs.events.clear()
                self.fs.nodes[path].secure = False
                self.assertIs(self._load().status, Status.REFUSED)
                self.assertNotIn(("open_relative", _PRIVATE, store._LEAF, False), self.fs.events)
                self.fs.nodes[path].secure = True

    def test_unsupported_volume_does_not_walk_to_profile(self):
        self.fs.local_ntfs = False
        self.assertIs(self._load().status, Status.REFUSED)
        self.assertEqual(self.fs.events, [("open_root", _ROOT)])

    def test_path_rejected_before_root_open(self):
        paths = (r"\\host\share\AppData", r"C:\Users\..\Fixture", r"C:\Users\CON .txt",
                 r"C:\Users\COM¹", r"C:\Users\Fixture:stream", r"C:\Users\\Fixture",
                 "C:\\Users\\Fixture ", r"C:Users\Fixture", r"\\?\C:\Users\Fixture")
        for path in paths:
            with self.subTest(path=path):
                self.fs.folder = path
                self.assertIs(self._load().status, Status.REFUSED)
        self.assertEqual(self.fs.events, [])

    def test_exact_sid_change_refuses_even_if_namespace_matches(self):
        def changed(_draft):
            self.fs.identity_now = store._Identity(_OTHER_SID, _OWNER.namespace)
            return WindowsSnapshotProtectResultV1(Protection.OK, _CIPHERTEXT)

        self.protect.side_effect = changed
        self.assertIs(self._create(), Status.REFUSED)
        self.assertEqual(self.fs.events, [])

    def test_wrong_decoded_owner_is_refused(self):
        self._existing()
        self.unprotect.side_effect = None
        self.unprotect.return_value = WindowsSnapshotUnprotectResultV1(
            Protection.OK, MemoryStorageSnapshotV1("1" * 32),
        )
        self.assertIs(self._load().status, Status.REFUSED)

    def test_competing_writer_preserves_winner_and_removes_only_owned_temporary(self):
        foreign = self.fs.add(_PRIVATE, directory=True)
        unrelated = self.fs.add(_PRIVATE + "\\.pending-someone-else.dpapi", content=b"keep")

        def winner(_node, destination):
            self.fs.add(destination, content=_OLDER_CIPHERTEXT)

        self.fs.publish_hook = winner
        self.assertIs(self._create(), Status.CONFLICT)
        self.assertIs(self.fs.nodes[_PRIVATE], foreign)
        self.assertIs(self.fs.nodes[unrelated.path], unrelated)
        self.assertEqual(self._pending(), [unrelated.path])
        self.assertEqual(self.fs.nodes[_DESTINATION].content, _OLDER_CIPHERTEXT)

    def test_definite_unsupported_atomic_publication_never_falls_back(self):
        def unsupported(_node, _destination):
            raise store._PublicationRejected()

        self.fs.publish_hook = unsupported
        self.assertIs(self._create(), Status.REFUSED)
        self.assertNotIn(_DESTINATION, self.fs.nodes)
        self.assertEqual(self._pending(), [])

    def test_short_write_or_flush_failure_does_not_publish(self):
        def failed(node):
            node.content = node.content[:4]
            raise OSError("synthetic write failure")

        self.fs.write_hook = failed
        self.assertIs(self._create(), Status.REFUSED)
        self.assertNotIn(_DESTINATION, self.fs.nodes)
        self.assertEqual(self._pending(), [])
        self.assertFalse(any(event[0] == "rename_attempt" for event in self.fs.events))

    def test_staging_identity_substitution_prevents_publish_and_cleanup(self):
        def change_identifier(node):
            node.identifier += 100

        self.fs.write_hook = change_identifier
        self.assertIs(self._create(), Status.UNVERIFIED)
        self.assertNotIn(_DESTINATION, self.fs.nodes)
        self.assertEqual(len(self._pending()), 1)
        self.assertFalse(any(effect[0] == "discard" for effect in self.fs.effects))

    def test_cleanup_failure_is_unverified(self):
        def failed(*_):
            raise OSError("synthetic failure")

        self.fs.write_hook = self.fs.discard_hook = failed
        self.assertIs(self._create(), Status.UNVERIFIED)
        self.assertNotIn(_DESTINATION, self.fs.nodes)
        self.assertEqual(len(self._pending()), 1)

    def test_ambiguous_publication_result_does_not_delete_any_artifact(self):
        def unknown(_node, _destination):
            raise OSError("synthetic rename error")

        self.fs.publish_hook = unknown
        self.assertIs(self._create(), Status.UNVERIFIED)
        self.assertEqual(len(self._pending()), 1)
        self.assertFalse(any(effect[0] == "discard" for effect in self.fs.effects))

    def test_post_publication_failure_never_undoes_publication(self):
        self.fs.fail_final_open = True
        self.assertIs(self._create(), Status.UNVERIFIED)
        self.assertEqual(self.fs.nodes[_DESTINATION].content, _CIPHERTEXT)
        self.assertEqual(self._pending(), [])

    def test_native_error_after_effect_never_undoes_publication(self):
        def publish_then_lose_result(node, destination):
            del self.fs.nodes[node.path]
            node.path = destination
            self.fs.nodes[destination] = node
            raise OSError("synthetic lost result after publication")

        self.fs.publish_hook = publish_then_lose_result
        self.assertIs(self._create(), Status.UNVERIFIED)
        self.assertEqual(self.fs.nodes[_DESTINATION].content, _CIPHERTEXT)
        self.assertEqual(self._pending(), [])
        self.assertFalse(any(effect[0] == "discard" for effect in self.fs.effects))

    def test_post_publication_different_file_id_is_unverified(self):
        original_open = self.fs.open_child

        def alternate(*args, **kwargs):
            if kwargs.get("verify_publication"):
                node = self.fs.nodes[_DESTINATION]
                self.fs.nodes[_DESTINATION] = _Node(node.path, 99, False, node.content)
            return original_open(*args, **kwargs)

        self.fs.open_child = alternate
        self.assertIs(self._create(), Status.UNVERIFIED)
        self.assertEqual(self.fs.nodes[_DESTINATION].identifier, 99)
        self.assertFalse(any(effect[0] == "discard" for effect in self.fs.effects))

    def test_release_failure_is_not_reported_as_success_or_missing(self):
        self.fs.fail_close_path = _PROFILE
        self.assertIs(self._load().status, Status.UNVERIFIED)
        self.assertIs(self._create(), Status.UNVERIFIED)
        self.assertEqual(self.fs.nodes[_DESTINATION].content, _CIPHERTEXT)

    def test_read_without_marker_refuses_if_a_writer_enters_during_the_read(self):
        self._existing()
        open_child = self.fs.open_child

        def enter_during_read(parent, name, **kwargs):
            if name == store._LEAF:
                self.fs.add(_WRITER_PATH)
            return open_child(parent, name, **kwargs)

        with patch.object(self.fs, "open_child", side_effect=enter_during_read):
            self.assertIs(self._load().status, Status.BUSY)
        self.assertEqual(self._load().snapshot, _DRAFT)
        self.assertEqual(self.fs.effects, [])

    def test_unsupported_platform_does_not_construct_native_adapter(self):
        with patch.object(store.sys, "platform", "fixture"), patch.object(store, "_WindowsNative") as api:
            self.assertIs(store.load_windows_memory_snapshot_v1().status, Status.UNSUPPORTED_PLATFORM)
            self.assertIs(store.create_windows_memory_snapshot_v1(_DRAFT), Status.UNSUPPORTED_PLATFORM)
            api.assert_not_called()


class WindowsSnapshotUpdateTests(unittest.TestCase):
    def setUp(self):
        self.fs = _Fixture()
        self.addCleanup(self.assertFalse, self.fs.handles)
        self.fs.add(_PRIVATE, directory=True)
        self.previous = self.fs.add(_DESTINATION, content=_OLDER_CIPHERTEXT)
        self.updated = _changed_snapshot(_OWNER.namespace)
        self.protect = self.enterContext(patch.object(store, "protect_windows_memory_snapshot_v1"))
        self.unprotect = self.enterContext(patch.object(store, "unprotect_windows_memory_snapshot_v1"))
        self.protect.return_value = WindowsSnapshotProtectResultV1(Protection.OK, _CIPHERTEXT)
        self.unprotect.side_effect = self._unprotect
        self.revision = self._load().revision
        self.assertIsNotNone(self.revision)

    def _unprotect(self, envelope):
        snapshots = {_CIPHERTEXT: self.updated, _OLDER_CIPHERTEXT: _DRAFT}
        if envelope in snapshots:
            return WindowsSnapshotUnprotectResultV1(Protection.OK, snapshots[envelope])
        return WindowsSnapshotUnprotectResultV1(Protection.INVALID_ENVELOPE)

    def _load(self):
        return store._operate(self.fs)

    def _update(self):
        return self._attempt(self.revision)

    def _attempt(self, revision):
        return store._operate(self.fs, self.updated, update=True, expected_revision=revision).status

    def _pending(self):
        return [path for path in self.fs.nodes if "\\.pending-" in path]

    def _assert_old(self):
        self.assertIs(self.fs.nodes[_DESTINATION], self.previous)
        self.assertEqual(self.previous.content, _OLDER_CIPHERTEXT)

    def test_update_publishes_new_ciphertext_and_revision(self):
        self.assertIs(self._update(), Status.OK)
        self.assertEqual(self.previous.content, _OLDER_CIPHERTEXT)
        self.assertNotIn(_DESTINATION, self.fs.nodes)
        self.assertEqual(store._parse_slot(self.fs.nodes[_ALTERNATE].content, store._ALTERNATE),
                         (_CIPHERTEXT, self.revision))
        self.assertLess(self.fs.effects.index(("publish", _ALTERNATE)),
                        self.fs.effects.index(("retire", _DESTINATION)))
        result = self._load()
        self.assertEqual(result.snapshot, self.updated)
        self.assertNotEqual(result.revision, self.revision)
        self.assertEqual(self._pending(), [])

    def test_public_update_uses_the_revision_from_public_load(self):
        with (patch.object(store.sys, "platform", "win32"),
              patch.object(store, "_WindowsNative", return_value=self.fs)):
            prior = store.load_windows_memory_snapshot_v1()
            result = store.update_windows_memory_snapshot_v1(self.updated, expected_revision=prior.revision)
            self.assertIs(result, Status.OK)
            self.assertEqual(store.load_windows_memory_snapshot_v1().snapshot, self.updated)

    def test_additional_updates_do_not_retain_generations_or_reuse_a_revision(self):
        self.assertIs(self._update(), Status.OK)
        second = self._load().revision
        self.assertIs(self._attempt(second), Status.OK)  # even identical ciphertext gets a new file ID
        self.assertNotEqual(self._load().revision, second)
        self.assertIs(self._attempt(second), Status.CONFLICT)
        self.assertEqual(set(self.fs.nodes), {_ROOT, _USERS, _PROFILE, _PRIVATE, _DESTINATION, _WRITER_PATH})

    def test_invalid_stale_and_missing_preconditions_never_stage(self):
        for invalid in (None, b"a" * 64, "A" * 64, "a" * 65):
            self.assertIs(self._attempt(invalid), Status.REFUSED)
        self.protect.assert_not_called()
        self.assertIs(self._attempt("a" * 64), Status.CONFLICT)
        self._assert_old()
        del self.fs.nodes[_DESTINATION]
        self.assertIs(self._update(), Status.MISSING)
        self.assertNotIn(_DESTINATION, self.fs.nodes)
        self.assertEqual(self._pending(), [])
        self.assertFalse(any(effect[0] == "write" for effect in self.fs.effects))

    def test_competing_writer_is_busy_then_stale(self):
        statuses = []
        self.fs.write_hook = lambda _: statuses.extend((self._update(), self._load().status))
        self.assertIs(self._update(), Status.OK)
        self.assertEqual(statuses, [Status.BUSY, Status.BUSY])
        self.assertIs(self._update(), Status.CONFLICT)
        self.assertEqual([event[0] for event in self.fs.effects].count("publish"), 1)
        self.assertEqual(self._pending(), [])

    def test_guard_requires_a_private_empty_regular_file_with_one_link(self):
        for field, value in (("secure", False), ("links", 2), ("reparse", True),
                             ("content", b"unrelated"), ("volume", 45)):
            with self.subTest(field=field):
                guard = self.fs.add(_WRITER_PATH)
                setattr(guard, field, value)
                self.assertIs(self._update(), Status.REFUSED)
                self._assert_old()
                self.assertIs(self.fs.nodes[_WRITER_PATH], guard)
        self.assertEqual(self.fs.effects, [])

    def test_substituted_destination_with_identical_ciphertext_is_refused(self):
        substitute = []

        def change_target(_node):
            substitute.append(self.fs.add(_DESTINATION, content=_OLDER_CIPHERTEXT))

        self.fs.write_hook = change_target
        self.assertIs(self._update(), Status.CONFLICT)
        self.assertIs(self.fs.nodes[_DESTINATION], substitute[0])
        self.assertEqual(self._pending(), [])
        self.assertFalse(any(event[0] == "rename_attempt" for event in self.fs.events))

    def test_corrupt_prior_fails_even_with_current_ciphertext_revision(self):
        self.previous.content = b"invalid envelope"
        evidence = store._Evidence(44, self.previous.identifier.to_bytes(16, "little"),
                                   len(self.previous.content))
        revision = store._revision(self.previous.content, evidence)
        self.assertIs(self._attempt(revision), Status.CORRUPT)
        self.assertIs(self.fs.nodes[_DESTINATION], self.previous)
        self.assertEqual(self._pending(), [])

    def test_owner_change_before_replace_refuses_and_withholds_cleanup(self):
        def change_owner(_node):
            self.fs.identity_now = store._Identity(_OTHER_SID, _OWNER.namespace)

        self.fs.write_hook = change_owner
        self.assertIs(self._update(), Status.UNVERIFIED)
        self._assert_old()
        self.assertEqual(len(self._pending()), 1)
        self.assertFalse(any(event[0] == "rename_attempt" for event in self.fs.events))

    def test_short_write_and_definite_rename_refusal_preserve_old_and_clean_owned_stage(self):
        unrelated = self.fs.add(_PRIVATE + "\\.pending-someone-else.dpapi", content=b"keep")
        self.fs.write_hook = lambda stage: setattr(stage, "content", stage.content[:4])
        self.assertIs(self._update(), Status.REFUSED)
        self.assertFalse(any(event[0] == "rename_attempt" for event in self.fs.events))
        self._assert_old()
        self.fs.write_hook = None

        def reject(*_):
            raise store._PublicationRejected(Status.BUSY)

        self.fs.publish_hook = reject
        self.assertIs(self._update(), Status.BUSY)
        self._assert_old()
        self.assertEqual(self._pending(), [unrelated.path])
        self.assertEqual(unrelated.content, b"keep")

    def test_ambiguous_replace_never_discards_or_reports_definite_failure(self):
        def lose_result(stage, destination):
            if after_effect:
                del self.fs.nodes[stage.path]
                stage.path = destination
                self.fs.nodes[destination] = stage
            raise OSError("synthetic loss of rename result")

        self.fs.publish_hook = lose_result
        for after_effect in (False, True):
            with self.subTest(after_effect=after_effect):
                self.assertIs(self._update(), Status.UNVERIFIED)
                self._assert_old()
                self.assertEqual(self._load().snapshot, self.updated if after_effect else _DRAFT)
                self.assertEqual(len(self._pending()), 1)
                self.assertFalse(any(effect[0] in ("discard", "retire") for effect in self.fs.effects))

    def test_cleanup_failure_is_unverified_and_writer_is_released(self):
        self.fs.write_hook = lambda stage: setattr(stage, "content", b"short")

        def fail_cleanup():
            raise OSError("synthetic cleanup failure")

        self.fs.discard_hook = fail_cleanup
        self.assertIs(self._update(), Status.UNVERIFIED)
        self._assert_old()
        self.assertEqual(len(self._pending()), 1)
        self.assertIsNone(self.fs.writer)

    def test_readback_failure_after_replace_must_be_reconciled(self):
        self.fs.fail_final_open = True
        self.assertIs(self._update(), Status.UNVERIFIED)
        self._assert_old()
        self.assertEqual(self._load().snapshot, self.updated)
        self.assertEqual(self._pending(), [])
        self.assertIs(self._update(), Status.CONFLICT)

    def test_no_replace_refuses_an_occupant_inserted_at_publication(self):
        def insert(_stage, destination):
            self.assertEqual(destination, _ALTERNATE)
            self.fs.add(destination, content=b"unrelated ciphertext")

        self.fs.publish_hook = insert
        self.assertIs(self._update(), Status.CONFLICT)
        self._assert_old()
        self.assertEqual(self.fs.nodes[_ALTERNATE].content, b"unrelated ciphertext")
        self.assertFalse(any(effect[0] == "retire" for effect in self.fs.effects))
        self.assertEqual(self._pending(), [])

    def test_prior_substitution_after_final_precheck_never_retires_the_substitute(self):
        substitute = []

        def change_prior(_stage, _destination):
            substitute.append(self.fs.add(_DESTINATION, content=_OLDER_CIPHERTEXT))

        self.fs.publish_hook = change_prior
        self.assertIs(self._update(), Status.UNVERIFIED)
        self.assertIs(self.fs.nodes[_DESTINATION], substitute[0])
        self.assertFalse(any(effect[0] == "retire" for effect in self.fs.effects))
        self.assertIs(self._load().status, Status.CONFLICT)

    def test_interrupted_retirement_reconciles_then_recycles_only_the_predecessor(self):
        def lose_retirement():
            raise OSError("synthetic loss of disposition result")

        self.fs.retire_hook = lose_retirement
        self.assertIs(self._update(), Status.UNVERIFIED)
        self._assert_old()
        recovered = self._load()
        self.assertEqual(recovered.snapshot, self.updated)
        self.assertNotEqual(recovered.revision, self.revision)
        self.assertIs(self._update(), Status.CONFLICT)

        self.fs.retire_hook = None
        self.fs.write_hook = lambda stage: setattr(stage, "content", stage.content[:4])
        self.assertIs(self._attempt(recovered.revision), Status.REFUSED)
        self.assertNotIn(_DESTINATION, self.fs.nodes)
        self.assertEqual(self._load().revision, recovered.revision)

        self.fs.write_hook = None
        self.assertIs(self._attempt(recovered.revision), Status.OK)
        self.assertNotIn(_ALTERNATE, self.fs.nodes)
        self.assertNotEqual(self._load().revision, recovered.revision)

    def test_unrelated_or_corrupt_second_slot_is_never_retired(self):
        self.fs.add(_WRITER_PATH)
        other = self.fs.add(_ALTERNATE, content=store._frame(_CIPHERTEXT, "a" * 64))
        self.assertIs(self._load().status, Status.CONFLICT)
        self.assertIs(self._update(), Status.CONFLICT)
        other.content = other.content[:-1] + bytes([other.content[-1] ^ 1])
        self.assertIs(self._load().status, Status.CORRUPT)
        self.assertIs(self._update(), Status.CORRUPT)
        self._assert_old()
        self.assertIs(self.fs.nodes[_ALTERNATE], other)
        self.assertEqual(self.fs.effects, [])

    def test_create_cannot_reinitialize_an_alternate_only_snapshot(self):
        self.assertIs(self._update(), Status.OK)
        revision = self._load().revision
        result = store._operate(self.fs, self.updated, create=True)
        self.assertIs(result.status, Status.CONFLICT)
        self.assertEqual(self._load().revision, revision)


class NativeSnapshotContractTests(unittest.TestCase):
    def setUp(self):
        self.native = store._WindowsNative.__new__(store._WindowsNative)

    def test_only_explicit_relative_not_found_means_missing(self):
        self.native._open = lambda *_: store._NAME_NOT_FOUND
        self.assertIsNone(self.native.open_child(12, store._LEAF, optional=True))
        self.native._open = lambda *_: 0xC000003A  # OBJECT_PATH_NOT_FOUND
        with self.assertRaises(store._Refused) as error:
            self.native.open_child(12, store._LEAF, optional=True)
        self.assertIs(error.exception.status, Status.REFUSED)

    def test_child_open_requests_parent_relative_no_follow_sharing(self):
        def opened(handle, access, attributes, io, size, flags, share, disposition, options, *_):
            attrs = ctypes.cast(attributes, ctypes.POINTER(store._ObjectAttributes)).contents
            name = attrs.name.contents
            self.assertEqual(ctypes.string_at(name.buffer, name.length).decode("utf-16-le"), store._LEAF)
            self.assertEqual((attrs.root, attrs.flags), (12, 0x1040))
            self.assertEqual((share, disposition, options), (1, 1, 0x200060))
            self.assertTrue(access & 0x80000000)
            ctypes.cast(handle, ctypes.POINTER(store.w.HANDLE)).contents.value = 41
            ctypes.cast(io, ctypes.POINTER(store._IoStatus)).contents.information = 1
            return 0

        self.native._open = opened
        self.assertEqual(self.native.open_child(12, store._LEAF), 41)

    def test_native_publish_requests_fixed_leaf_no_replace_on_pinned_parent(self):
        def renamed(handle, _io, buffer, length, kind):
            self.assertEqual((handle, kind), (41, 10))
            rename = store._RenameInformation.from_buffer(buffer)
            offset = store._RenameInformation.name.offset
            self.assertEqual((rename.flags, rename.root, rename.name_length), (0, 12, length - offset))
            self.assertEqual(buffer.raw[offset:length].decode("utf-16-le"), store._LEAF)
            return 0

        self.native._set = renamed
        self.native.publish_new(41, 12)

    def test_native_update_requests_only_handle_relative_no_replace(self):
        calls = []

        def renamed(handle, _io, buffer, length, kind):
            rename = store._RenameInformation.from_buffer(buffer)
            offset = store._RenameInformation.name.offset
            calls.append((handle, kind, rename.flags, rename.root, rename.name_length))
            self.assertEqual(buffer.raw[offset:length].decode("utf-16-le"), store._ALTERNATE)
            return 0xC00000BB  # STATUS_NOT_SUPPORTED

        self.native._set = renamed
        with self.assertRaises(store._PublicationRejected):
            self.native.publish_new(41, 12, store._ALTERNATE)
        with self.assertRaises(store._PublicationRejected):
            self.native.publish_new(41, 12, "other.dpapi")
        self.assertEqual(calls, [(41, 10, 0, 12, len(store._ALTERNATE.encode("utf-16-le")))])

    def test_prior_pin_requests_delete_access_and_denies_write_and_delete_sharing(self):
        calls = []

        def opened(handle, access, _attributes, io, _size, _flags, share, disposition, options, *_):
            calls.append((access, share, disposition, options))
            ctypes.cast(handle, ctypes.POINTER(store.w.HANDLE)).contents.value = 41
            ctypes.cast(io, ctypes.POINTER(store._IoStatus)).contents.information = 1
            return 0

        self.native._open = opened
        self.assertEqual(self.native.open_child(12, store._LEAF, delete_access=True), 41)
        self.assertEqual(self.native.open_child(12, store._LEAF, verify_prior=True), 41)
        self.assertEqual(calls, [(0x80130000, 1, 1, 0x200060), (0x80120000, 5, 1, 0x200060)])

    def test_writer_guard_open_is_exclusive_read_by_fixed_relative_name(self):
        def opened(handle, access, attributes, io, _size, _flags, share, disposition, options, *_):
            attrs = ctypes.cast(attributes, ctypes.POINTER(store._ObjectAttributes)).contents
            name = attrs.name.contents
            self.assertEqual(ctypes.string_at(name.buffer, name.length).decode("utf-16-le"), store._WRITER)
            self.assertEqual((attrs.root, attrs.flags), (12, 0x1040))
            self.assertEqual((share, disposition, options), (0, 1, 0x200060))
            self.assertTrue(access & 0x80000000)
            self.assertFalse(access & 0x40010000)
            ctypes.cast(handle, ctypes.POINTER(store.w.HANDLE)).contents.value = 41
            ctypes.cast(io, ctypes.POINTER(store._IoStatus)).contents.information = 1
            return 0

        self.native._open = opened
        self.assertEqual(self.native.open_child(12, store._WRITER, exclusive=True), 41)
        with self.assertRaises(store._Refused):
            self.native.open_child(12, store._LEAF, exclusive=True)

    def test_native_rename_definite_and_ambiguous_failures_are_distinct(self):
        for ntstatus, status in ((store._NAME_COLLISION, Status.CONFLICT),
                                 (store._SHARING_VIOLATION, Status.BUSY),
                                 (0xC00000BB, Status.REFUSED)):
            with self.subTest(ntstatus=ntstatus):
                self.native._set = lambda *_: ntstatus
                with self.assertRaises(store._PublicationRejected) as error:
                    self.native.publish_new(41, 12)
                self.assertIs(error.exception.status, status)
        self.native._set = lambda *_: 0xC0000022  # ACCESS_DENIED
        with self.assertRaises(store._Refused) as error:
            self.native.publish_new(41, 12)
        self.assertIs(type(error.exception), store._Refused)
        self.assertIs(error.exception.status, Status.UNVERIFIED)

    def test_handle_inspection_requires_type_path_volume_id_and_link_evidence(self):
        self.native._type = lambda _: 1
        attributes, tag, links, path = 0x80, 0, 1, _DESTINATION

        def legacy(_handle, output):
            info = ctypes.cast(output, ctypes.POINTER(store._FileInfo)).contents
            info.attributes, info.links, info.size_low = attributes, links, 17
            return True

        def extended(_handle, kind, output, _size):
            if kind == 9:
                info = ctypes.cast(output, ctypes.POINTER(store._TagInfo)).contents
                info.attributes, info.tag = attributes, tag
            elif kind == 18:
                info = ctypes.cast(output, ctypes.POINTER(store._FileId)).contents
                info.volume, info.identifier[0] = 44, 7
            return True

        def final_name(_handle, output, _capacity, _flags):
            output.value = "\\\\?\\" + path
            return len(output.value)

        self.native._info = legacy
        self.native._info_ex = extended
        self.native._name = final_name
        self.native._check_security = lambda *_: None
        result = self.native.inspect(41, _DESTINATION, _OWNER)
        self.assertEqual(result, store._Evidence(44, (7).to_bytes(16, "little"), 17))
        for attributes, tag, links, path in (
            (0x400, 0xA000000C, 1, _DESTINATION),  # symbolic link
            (0x1000, 0, 1, _DESTINATION),  # offline placeholder
            (0x80, 0, 2, _DESTINATION),  # hard link
            (0x80, 0, 1, _DESTINATION.upper()),  # unexpected alias or spelling
        ):
            with self.subTest(attributes=attributes, links=links, path=path):
                with self.assertRaises(store._Refused):
                    self.native.inspect(41, _DESTINATION, _OWNER)

    def _descriptor(self, entries, *, owner=_SID, control=0x1004):
        """Install bounded, test-owned buffers returned by mock Win32 calls."""
        aces = [struct.pack("<BBHI", kind, flags, 8 + len(sid), mask) + sid
                for kind, flags, mask, sid in entries]
        acl = ctypes.create_string_buffer(struct.pack("<BBHHH", 2, 0, 8 + sum(map(len, aces)),
                                                       len(aces), 0) + b"".join(aces))
        principal = ctypes.create_string_buffer(owner)
        descriptor = ctypes.create_string_buffer(32)

        def pointer(out, value):
            ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p)).contents.value = value

        def security(_handle, _kind, _flags, owner_out, _group, dacl_out, _sacl, output):
            pointer(owner_out, ctypes.addressof(principal))
            pointer(dacl_out, ctypes.addressof(acl))
            pointer(output, ctypes.addressof(descriptor))
            return 0

        def descriptor_control(_descriptor, flags, _revision):
            ctypes.cast(flags, ctypes.POINTER(store.w.WORD)).contents.value = control
            return True

        def ace(_acl, index, result):
            pointer(result, ctypes.addressof(acl) + 8 + sum(map(len, aces[:index])))
            return True

        self.native._security = security
        self.native._control = descriptor_control
        self.native._valid_acl = lambda *_: True
        self.native._get_ace = ace
        self.native._tokens = type("TokenOracle", (), {"is_valid_sid": staticmethod(lambda *_: True)})()
        self.native._sid_size = lambda *_: len(owner)
        self.native._free = lambda *_: None

    @staticmethod
    def _private_entries():
        system = bytes.fromhex("010100000000000512000000")
        admins = bytes.fromhex("01020000000000052000000020020000")
        return [(0, 0, store._ALL_FILE_ACCESS, sid) for sid in (_SID, system, admins)]

    def test_private_acl_requires_exact_owner_protection_and_trustees(self):
        entries = self._private_entries()
        self._descriptor(entries)
        self.native._check_security(41, _OWNER, "private")
        for acl, owner, control in (
            (entries, _OTHER_SID, 0x1004),
            (entries, _SID, 4),
            (entries + [(0, 0, 1, _OTHER_SID)], _SID, 0x1004),
            (entries[:2], _SID, 0x1004),
            ([(0, 0x10, store._ALL_FILE_ACCESS, _SID), *entries[1:]], _SID, 0x1004),
            ([(1, 0, store._ALL_FILE_ACCESS, _SID), *entries[1:]], _SID, 0x1004),
        ):
            with self.subTest(acl=acl, owner=owner, control=control):
                self._descriptor(acl, owner=owner, control=control)
                with self.assertRaises(store._Refused):
                    self.native._check_security(41, _OWNER, "private")

    def test_untrusted_ancestor_trustee_cannot_mutate_existing_chain(self):
        entries = self._private_entries()
        for mask in (0x100, 0x40, 0x10000, 0x40000, 0x80000, 0x40000000):
            with self.subTest(mask=mask):
                self._descriptor(entries + [(0, 0, mask, _OTHER_SID)])
                with self.assertRaises(store._Refused):
                    self.native._check_security(41, _OWNER, "ancestor")
        self._descriptor(entries + [(0, 0, 4, _OTHER_SID)])
        self.native._check_security(41, _OWNER, "ancestor")
        with self.assertRaises(store._Refused):
            self.native._check_security(41, _OWNER, "profile")


class _NativeFixture(store._WindowsNative):
    """Real Win32/DPAPI through a fresh private sibling of the live directory."""

    def __init__(self, stack):
        super().__init__()
        self._fixture_path = None
        self._created = {}
        self.calls = []
        native_open, native_set = self._open, self._set

        def traced_open(handle, access, attributes, *args):
            attrs = ctypes.cast(attributes, ctypes.POINTER(store._ObjectAttributes)).contents
            name = attrs.name.contents
            leaf = ctypes.string_at(name.buffer, name.length).decode("utf-16-le")
            status = native_open(handle, access, attributes, *args)
            if leaf == store._WRITER:
                self.calls.append(("guard-open", status & 0xFFFFFFFF))
            elif leaf in store._SLOTS:
                share = args[3]
                if share == 7:
                    step = "publication-readback"
                elif share == 5:
                    step = "delete-probe" if access & 0x10000 else "prior-recheck"
                else:
                    step = "prior-open" if access & 0x10000 else "slot-open"
                self.calls.append((step, status & 0xFFFFFFFF))
            elif leaf.startswith(".pending-"):
                self.calls.append(("stage-open", status & 0xFFFFFFFF))
            return status

        def traced_set(handle, io, buffer, size, kind):
            status = native_set(handle, io, buffer, size, kind)
            self.calls.append((f"set-class-{kind}", status & 0xFFFFFFFF))
            return status

        self._open, self._set = traced_open, traced_set
        self._owner = self.identity()
        profile, path, self._fixture_volume = store._profile(self, stack, self._owner)
        leaf = ".nayeon-snapshot-test-" + uuid4().hex
        fixture_path = path + "\\" + leaf
        store._same_identity(self, self._owner)
        root = self.open_child(profile, leaf, directory=True, create=self._owner)
        try:
            evidence = self._inspect_owned(root, fixture_path, directory=True)
            stack.callback(self._cleanup, profile, leaf, fixture_path, evidence)
        finally:
            self.close(root)
        self._fixture_path = fixture_path

    def trace(self):
        return ", ".join(f"{step}=0x{status:08X}" for step, status in self.calls)

    def known_folder(self):
        if self._fixture_path is None:
            return super().known_folder()
        return self._fixture_path

    def open_child(self, parent, name, **kwargs):
        handle = super().open_child(parent, name, **kwargs)
        if self._fixture_path is not None and kwargs.get("create") is not None:
            path = self._fixture_path + "\\" + store._DIRECTORY
            is_directory = name == store._DIRECTORY
            if not is_directory:
                path += "\\" + name
            try:
                self._created[name] = self._inspect_owned(handle, path, directory=is_directory)
            except BaseException:
                self.close(handle)
                raise
        return handle

    def _inspect_owned(self, handle, path, *, directory=False):
        store._same_identity(self, self._owner)
        return store._inspect_child(self, handle, path, self._owner, self._fixture_volume,
                                    directory=directory)

    @staticmethod
    def _same_file(left, right):
        return (left.volume, left.file_id) == (right.volume, right.file_id)

    def _open_for_cleanup(self, parent, name, *, directory=False):
        return self._open_child(parent, name, directory, True, None, False, False,
                                delete_access=True)

    def _cleanup(self, profile, leaf, path, evidence):
        # Only fixed fixture names and the exact FILE_CREATE results are eligible.
        # Directory disposition fails if anything unexpected remains inside.
        root = self._open_for_cleanup(profile, leaf, directory=True)
        if root is None:
            raise store._Refused()
        try:
            if not self._same_file(self._inspect_owned(root, path, directory=True), evidence):
                raise store._Refused()
            directory = self._created.get(store._DIRECTORY)
            if directory is not None:
                self._cleanup_storage(root, path, directory)
            self.mark_for_deletion(root)
        finally:
            self.close(root)
        remaining = self.open_child(profile, leaf, directory=True, optional=True)
        if remaining is not None:
            self.close(remaining)
            raise store._Refused(Status.UNVERIFIED)

    def _cleanup_storage(self, root, path, evidence):
        parent = self._open_for_cleanup(root, store._DIRECTORY, directory=True)
        if parent is None:
            raise store._Refused()
        try:
            path += "\\" + store._DIRECTORY
            if not self._same_file(self._inspect_owned(parent, path, directory=True), evidence):
                raise store._Refused()
            stages = {name: value for name, value in self._created.items() if name.startswith(".pending-")}
            for name, staged in stages.items():
                self._cleanup_file(parent, path, name, (staged,))
            for name in store._SLOTS:
                self._cleanup_file(parent, path, name, tuple(stages.values()))
            if store._WRITER in self._created:
                self._cleanup_file(parent, path, store._WRITER, (self._created[store._WRITER],))
            self.mark_for_deletion(parent)
        finally:
            self.close(parent)

    def _cleanup_file(self, parent, path, name, allowed):
        handle = self._open_for_cleanup(parent, name)
        if handle is None:
            return
        try:
            evidence = self._inspect_owned(handle, path + "\\" + name)
            if not any(self._same_file(evidence, prior) for prior in allowed):
                raise store._Refused()
            self.mark_for_deletion(handle)
        finally:
            self.close(handle)


@unittest.skipUnless(sys.platform == "win32" and os.environ.get("NAYEON_SNAPSHOT_NATIVE_FIXTURE") == "1",
                     "requires opt-in isolated Windows NTFS fixture")
class NativeSnapshotIsolatedFixtureTests(unittest.TestCase):
    def setUp(self):
        self.native = _NativeFixture(self.enterContext(ExitStack()))
        self.original = MemoryStorageSnapshotV1(self.native._owner.namespace)

    def _load(self):
        return store._operate(self.native)

    def _create(self):
        return store._operate(self.native, self.original, create=True).status

    def test_native_initial_publication_and_load(self):
        self.assertIs(self._load().status, Status.MISSING)
        self.assertFalse(self.native._created)
        self.assertIs(self._create(), Status.OK)
        prior = self._load()
        self.assertIs(prior.status, Status.OK)
        self.assertEqual(prior.snapshot, self.original)
        self.assertIsNotNone(prior.revision)
        self.assertIs(self._create(), Status.CONFLICT)
        self.assertEqual(self._load().revision, prior.revision)

    def test_native_guarded_update_contention_and_short_stage(self):
        self.assertIs(self._create(), Status.OK)
        prior = self._load()
        self.assertIs(prior.status, Status.OK)
        updated = _changed_snapshot(self.native._owner.namespace)

        def update():
            return store._operate(self.native, updated, update=True, expected_revision=prior.revision).status

        with ExitStack() as stack:
            owner = self.native._owner
            parent, path, volume = store._storage(self.native, stack, owner, create=False, update=True)
            store._writer_guard(self.native, stack, parent, path, owner, volume)
            self.native.calls.clear()
            self.assertIs(update(), Status.BUSY, self.native.trace())
            self.assertEqual(self.native.calls, [("guard-open", store._SHARING_VIOLATION)])

        # A reader that did not share DELETE prevents admission of the
        # retirement-capable prior handle before any stage is created.
        with ExitStack() as stack:
            parent, _, _ = store._storage(self.native, stack, owner, create=False, update=False)
            reader = self.native.open_child(parent, store._LEAF)
            stack.callback(self.native.close, reader)
            self.native.calls.clear()
            self.assertIs(update(), Status.BUSY, self.native.trace())
            self.assertEqual(self.native.calls, [("guard-open", 0), ("prior-open", store._SHARING_VIOLATION)])

        actual_write = self.native.write_and_flush

        def short_stage(handle, data):
            actual_write(handle, data[:4])

        names_before = set(self.native._created)
        self.native.calls.clear()
        with patch.object(self.native, "write_and_flush", side_effect=short_stage):
            self.assertIs(update(), Status.REFUSED, self.native.trace())
        self.assertNotIn(("set-class-10", 0), self.native.calls)
        self.assertIn(("set-class-13", 0), self.native.calls)
        self.assertEqual(self._load().revision, prior.revision)
        short_names = self.native._created.keys() - names_before
        self.assertEqual(len(short_names), 1)
        with ExitStack() as stack:
            parent, _, _ = store._storage(self.native, stack, owner, create=False, update=False)
            remaining = self.native.open_child(parent, short_names.pop(), optional=True)
            if remaining is not None:
                stack.callback(self.native.close, remaining)
            self.assertIsNone(remaining)

        publish = self.native.publish_new

        def publish_while_prior_is_pinned(stage, parent, target):
            self.assertEqual(target, store._ALTERNATE)
            # The probe reciprocates the updater's DELETE access, so a sharing
            # violation proves the prior handle itself is still denying DELETE.
            with self.assertRaises(store._Refused) as blocked:
                unexpected = self.native._open_child(parent, store._LEAF, False, False, None,
                                                     False, False, delete_access=True, verify_prior=True)
                self.native.close(unexpected)
            self.assertIs(blocked.exception.status, Status.BUSY)
            publish(stage, parent, target)

        self.native.calls.clear()
        with patch.object(self.native, "publish_new", side_effect=publish_while_prior_is_pinned):
            self.assertIs(update(), Status.OK, self.native.trace())
        published = self.native.calls.index(("set-class-10", 0))
        readback = self.native.calls.index(("publication-readback", 0))
        retired = self.native.calls.index(("set-class-13", 0))
        self.assertIn(("delete-probe", store._SHARING_VIOLATION), self.native.calls[:published])
        self.assertLess(published, readback)
        self.assertLess(readback, retired)
        self.assertNotIn(("set-class-65", 0), self.native.calls)
        current = self._load()
        self.assertIs(current.status, Status.OK)
        self.assertEqual(current.snapshot, updated)
        self.assertNotEqual(current.revision, prior.revision)
        self.assertIs(update(), Status.CONFLICT)
        self.assertEqual(self._load().revision, current.revision)

    def test_native_legacy_replace_reports_exact_failure_boundary(self):
        self.assertIs(self._create(), Status.OK)
        before = self._load()
        self.assertIs(before.status, Status.OK)
        owner = self.native._owner
        self.native.calls.clear()
        with ExitStack() as stack:
            stack.callback(lambda: print("Legacy NTFS update operations: " + self.native.trace(), flush=True))
            parent, directory, volume = store._storage(self.native, stack, owner, create=False, update=True)
            store._writer_guard(self.native, stack, parent, directory, owner, volume)
            prior = self.native.open_child(parent, store._LEAF)
            stack.callback(self.native.close, prior)
            data, _ = store._checked_read(self.native, prior, directory + "\\" + store._LEAF, owner, volume)
            name = ".pending-" + uuid4().hex + ".dpapi"
            stage = self.native.open_child(parent, name, create=owner)
            stack.callback(self.native.close, stage)
            self.native.write_and_flush(stage, data)
            copied, _ = store._checked_read(self.native, stage, directory + "\\" + name, owner, volume)
            self.assertTrue(copied == data)
            duplicate = self.native.open_child(parent, store._LEAF)
            try:
                copied, _ = store._checked_read(self.native, duplicate,
                                                directory + "\\" + store._LEAF, owner, volume)
                self.assertTrue(copied == data)
            finally:
                self.native.close(duplicate)

            # Reproduce the former class and flags on synthetic files only.
            encoded = store._LEAF.encode("utf-16-le")
            offset = store._RenameInformation.name.offset
            buffer = ctypes.create_string_buffer(offset + len(encoded))
            rename = store._RenameInformation.from_buffer(buffer)
            rename.flags, rename.root, rename.name_length = 3, parent, len(encoded)
            ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
            io = store._IoStatus()
            status = self.native._set(stage, ctypes.byref(io), buffer, len(buffer), 65) & 0xFFFFFFFF
            self.assertIn(status, (0, store._SHARING_VIOLATION), self.native.trace())
            if status == 0:
                self.assertTrue(not io.result)
        after = self._load()
        self.assertIs(after.status, Status.OK)
        self.assertTrue(after.snapshot == self.original)
        self.assertEqual(after.revision == before.revision, status == store._SHARING_VIOLATION)

    def test_native_readback_failure_leaves_prior_and_recovers_next_update(self):
        self.assertIs(self._create(), Status.OK)
        before = self._load()
        self.assertIs(before.status, Status.OK)
        updated = _changed_snapshot(self.native._owner.namespace)
        open_child = self.native.open_child

        def lose_readback(parent, name, **kwargs):
            if name == store._ALTERNATE and kwargs.get("verify_publication"):
                raise store._Refused()
            return open_child(parent, name, **kwargs)

        self.native.calls.clear()
        with patch.object(self.native, "open_child", side_effect=lose_readback):
            result = store._operate(self.native, updated, update=True, expected_revision=before.revision)
            self.assertIs(result.status, Status.UNVERIFIED, self.native.trace())
        self.assertIn(("set-class-10", 0), self.native.calls)
        self.assertFalse(any(step == "set-class-13" for step, _ in self.native.calls))
        owner = self.native._owner
        with ExitStack() as stack:
            parent, path, volume = store._storage(self.native, stack, owner, create=False, update=False)
            prior = self.native.open_child(parent, store._LEAF)
            stack.callback(self.native.close, prior)
            data, evidence = store._checked_read(self.native, prior, path + "\\" + store._LEAF,
                                                 owner, volume)
            self.assertTrue(store._revision(data, evidence) == before.revision)
        current = self._load()
        self.assertIs(current.status, Status.OK)
        self.assertTrue(current.snapshot == updated)
        self.assertTrue(current.revision != before.revision)
        stale = store._operate(self.native, updated, update=True, expected_revision=before.revision)
        self.assertIs(stale.status, Status.CONFLICT)
        recovered = store._operate(self.native, self.original, update=True, expected_revision=current.revision)
        self.assertIs(recovered.status, Status.OK, self.native.trace())
        final = self._load()
        self.assertIs(final.status, Status.OK)
        self.assertTrue(final.snapshot == self.original)
        self.assertTrue(final.revision != current.revision)


if __name__ == "__main__":
    unittest.main()
