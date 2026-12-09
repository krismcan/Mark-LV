"""Causal controls for the exact successor and both previous verifier prefixes."""
import hashlib
from pathlib import Path
import re
import stat
import unittest
from unittest import mock

from tests import phase9_conversation_scope_migration as successor
from tests import phase9_functional_scope_migration as functional
from tests import phase9_memory_scope_migration as memory
from tests import phase_8_30_scope_migration as legacy
from tests import phase_8_36_scope_migration as phase836
from tests.test_phase9_functional_scope_integrity import (
    ANCESTORS, ANCESTRY_QUERY, FLAGS, IGNORED, INDEX, UNTRACKED, candidate,
)


class Phase9ConversationScopeTests(unittest.TestCase):
    def test_live_projection_and_legacy_route_reach_successor(self):
        state = phase836.assert_836_integrity()
        self.assertIn(state, memory.STATES)
        memory.assert_live_head(self, state)
        new = set(successor.MEMORY_SOURCES)
        extra = {"nayeon/memory/conversation_context.py.bak", "NAYEON/memory/conversation_context.py"}
        self.assertEqual(legacy.approved_830_files(new | extra), extra)
        with mock.patch.object(memory, "assert_phase9_integrity", return_value=True):
            with self.assertRaisesRegex(AssertionError, "Unadmitted Phase 9 Memory projection"):
                memory.project_memory_sources(new)

    def test_all_three_topologies_reach_authenticated_ancestry_and_delta(self):
        for state in memory.STATES:
            with self.subTest(state=state), candidate(state, conversation=True) as (calls, child):
                self.assertEqual(memory.assert_phase9_integrity(), state)
            self.assertIn(("cat-file", "commit", successor.PARENT), calls)
            self.assertIn(("cat-file", "tag", memory.B_TAG_OBJECT), calls)
            self.assertIn(memory.RAW + (functional.ACTIVATION_BASE, successor.PARENT), calls)
            self.assertIn(INDEX, calls)
            self.assertIn(FLAGS, calls)
            self.assertIn(memory.RAW + ("--cached",), calls)
            actual = child if state == "EXACT_CHILD" else successor.PARENT
            self.assertEqual([q for q in calls if q[:2] == ANCESTRY_QUERY], [
                (*ANCESTRY_QUERY, ancestor, actual)
                for ancestor in (*ANCESTORS, functional.ACTIVATION_BASE, successor.PARENT)
            ])
            if state != "COMPLETE_UNSTAGED":
                self.assertEqual(sum(q[:2] == ("cat-file", "blob") for q in calls), 13)
            if state == "EXACT_CHILD":
                self.assertIn(memory.RAW + (successor.PARENT, child), calls)

    def test_reject_partial_stage_addition_or_modification_and_invalid_child_parents(self):
        for missing in (successor.SELF, functional.SELF):
            with self.subTest(missing=missing), candidate("EXACT_STAGED", conversation=True,
                                                          omit_stage=missing):
                with self.assertRaisesRegex(AssertionError, "Conversation partial stage"):
                    memory.assert_phase9_integrity()
        with candidate("EXACT_CHILD", conversation=True) as (_, good_child):
            self.assertEqual(memory.assert_phase9_integrity(), "EXACT_CHILD")
        for parents in ([good_child], [functional.ACTIVATION_BASE],
                        [successor.PARENT, functional.ACTIVATION_BASE]):
            with self.subTest(parents=parents), candidate("EXACT_CHILD", conversation=True,
                                                         parents=parents) as (calls, child):
                with self.assertRaisesRegex(AssertionError, "Conversation expected a sole direct child"):
                    memory.assert_phase9_integrity()
                self.assertIn(("cat-file", "commit", child), calls)
                self.assertNotIn(INDEX, calls)

    def test_git_blobs_ignored_inventory_untracked_alias_and_manifest_are_causal(self):
        oid = memory.prior._blob(memory.byok._disk(successor.SELF))
        for state, query, suffix, reason in (
            ("COMPLETE_UNSTAGED", ("cat-file", "commit", successor.PARENT), b"x", "commit object mismatch"),
            ("COMPLETE_UNSTAGED", ("show", successor.PARENT + ":" + memory.SELF), b"x",
             "historical fixture blob changed"),
            ("COMPLETE_UNSTAGED", UNTRACKED, b"extra.py\0", "unexpected Git inventory"),
            ("COMPLETE_UNSTAGED", UNTRACKED, b"nayeon/Memory/alias.py\0", "Aliased 8.37 Git path"),
            ("COMPLETE_UNSTAGED", IGNORED, b"tests/__pycache__/extra.pyc\0", "unexpected Git inventory"),
            ("EXACT_STAGED", ("cat-file", "blob", oid), b"x", "Conversation Git blob byte mismatch"),
        ):
            reached = []

            def corrupt(args, raw):
                if args == query:
                    reached.append(args)
                    return raw + suffix
                return raw

            with self.subTest(query=query), candidate(state, conversation=True, transform=corrupt):
                with self.assertRaisesRegex(AssertionError, reason):
                    memory.assert_phase9_integrity()
            self.assertEqual(reached, [query])
        with mock.patch.dict(successor.SHA256, {successor.SELF: "0" * 64}):
            with self.assertRaisesRegex(AssertionError, "unfinalized manifest"):
                memory.assert_phase9_integrity()

    def test_reparse_inventory_refuses_before_pins(self):
        original = Path.lstat
        target = memory.ROOT / "nayeon/memory"

        def linked(path):
            if path == target:
                return mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return original(path)

        with mock.patch.object(Path, "lstat", linked), mock.patch.object(
                successor, "_check_pin", wraps=successor._check_pin) as pins:
            with self.assertRaisesRegex(AssertionError, "linked or reparse disk entry: nayeon/memory"):
                memory.assert_phase9_integrity()
            pins.assert_not_called()

    def test_raw_status_refuses_rename_in_each_topology(self):
        for state in memory.STATES:
            reached = []

            def corrupt(args, raw):
                match = (args[:-1] == memory.RAW + (successor.PARENT,) if state == "EXACT_CHILD"
                         else args == (memory.RAW if state == "COMPLETE_UNSTAGED"
                                       else memory.RAW + ("--cached",)))
                if match:
                    self.assertIn(b" M\0", raw)
                    reached.append(args)
                    return raw.replace(b" M\0", b" R100\0", 1)
                return raw

            reason = "Untrusted 8.37 disk delta" if state == "COMPLETE_UNSTAGED" else "raw delta status"
            with self.subTest(state=state), candidate(state, conversation=True, transform=corrupt):
                with self.assertRaisesRegex(AssertionError, reason):
                    memory.assert_phase9_integrity()
            self.assertEqual(len(reached), 1)

    def test_repin_cannot_replace_either_original_verifier_prefix(self):
        disk = memory.byok._disk
        for path in (functional.SELF, memory.SELF):
            altered = b"# changed authenticated prefix\n" + disk(path)
            pin = hashlib.sha256(altered).hexdigest()
            with self.subTest(path=path), mock.patch.dict(successor.SHA256, {path: pin}), \
                    mock.patch.object(memory.byok, "_disk",
                                      side_effect=lambda name: altered if name == path else disk(name)):
                with self.assertRaisesRegex(AssertionError, "verifier prefix mismatch: " + re.escape(path)):
                    memory.assert_phase9_integrity()

    def test_self_pin_is_one_exact_literal_and_covers_other_raw_bytes(self):
        raw = memory.byok._disk(successor.SELF)
        successor._check_pin(successor.SELF, raw)
        marker = successor._SELF_PIN.search(raw)
        start, end = marker.span(1)
        for altered in (raw + marker[0] + b"\n", raw[:start] + b"0" * 64 + raw[end:]):
            with self.assertRaisesRegex(AssertionError, "self pin literal mismatch"):
                successor._check_pin(successor.SELF, altered)
        with self.assertRaisesRegex(AssertionError, "Conversation candidate byte mismatch"):
            successor._check_pin(successor.SELF, raw + b"\r\n")

    def test_legacy_routes_recheck_modified_and_added_production_bytes(self):
        disk = memory.byok._disk
        for path in sorted(successor.MEMORY_SOURCES | {
                "nayeon/desktop_alpha/application.py", "nayeon/desktop_alpha/conversation_session.py",
                "nayeon/desktop_alpha/memory_local_admission.py"}):
            reads = []

            def corrupt(name):
                raw = disk(name)
                if name == path:
                    reads.append(name)
                    return raw + b"\r\n"
                return raw

            for verify in (phase836.assert_836_integrity, memory.byok.historical.assert_byok_integrity):
                with self.subTest(path=path, verify=verify), mock.patch.object(memory.byok, "_disk", corrupt):
                    with self.assertRaisesRegex(AssertionError, "candidate byte mismatch: " + re.escape(path)):
                        verify()
            self.assertEqual(reads, [path, path])
