"""Causal qualification controls using real frozen history and candidate bytes."""
from contextlib import contextmanager, ExitStack
import hashlib
from pathlib import Path
import re
import stat
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import phase9_conversation_scope_migration as successor
from tests import phase9_functional_scope_migration as functional
from tests import phase9_memory_scope_migration as memory
from tests import phase_8_30_scope_migration as legacy
from tests import phase_8_36_scope_migration as phase836
from tests import phase_8_37_scope_migration as phase837
from tests.test_phase8_byok_b_scope_integrity import delta, inventory
from tests.test_phase9_memory_scope_integrity import historical_disk
from tests import test_presentation_configuration_view as presentation


HEAD = ("rev-parse", "HEAD")
BRANCH_REF = ("show-ref", "--verify", "--hash", "--", "refs/heads/" + memory.BRANCH)
INDEX = ("ls-files", "--stage", "-z")
FLAGS = ("ls-files", "--debug", "--sparse", "-z")
UNTRACKED = ("ls-files", "--others", "--exclude-standard", "-z")
IGNORED = ("ls-files", "--others", "--ignored", "--exclude-standard", "-z")
PRESENTATION_TEST = "tests/test_presentation_configuration_view.py"
ANCESTORS = (phase837.PROTECTED, memory.byok.PARENT, memory.B_COMMIT)
ANCESTRY_QUERY = ("merge-base", "--is-ancestor")


@contextmanager
def candidate(state, *, transform=None, omit_stage=None, parents=None, activation=False,
              conversation=False):
    """Supply synthetic topology records with authenticated history and exact bytes."""
    actual = legacy._git
    disk = memory.byok._disk
    qualified = memory._tree(functional.ACTIVATION_BASE_TREE)
    if conversation:
        parent, base = successor.PARENT, memory._tree(successor.PARENT_TREE)
        added, modified = successor.ADDED, successor.MODIFIED
        raw = {path: disk(path) for path in added | modified}
    elif activation:
        parent, base = functional.ACTIVATION_BASE, qualified
        added, modified = frozenset(), functional.ACTIVATION_MODIFIED
        published = memory._tree(successor.PARENT_TREE)
        raw = {path: memory.verified_fixture_blob(actual, successor.PARENT, published, path)
               for path in modified}
    else:
        parent, base = functional.PARENT, memory._tree(functional.PARENT_TREE)
        added, modified = functional.ADDED, functional.MODIFIED
        raw = {path: memory.verified_fixture_blob(actual, functional.ACTIVATION_BASE, qualified, path)
               for path in added | modified}
    blobs = {memory.prior._blob(data): data for data in raw.values()}
    expected = {**base, **{p: ("100644", memory.prior._blob(data)) for p, data in raw.items()}}
    tree = memory._tree_oid(expected)
    parent_headers = [parent] if parents is None else parents
    payload = (f"tree {tree}\n" + "".join(f"parent {p}\n" for p in parent_headers)
               + "author Fixture <fixture@example.invalid> 0 +0000\n"
                 "committer Fixture <fixture@example.invalid> 0 +0000\n\n"
                 "Synthetic functional qualification child\n").encode("ascii")
    child = memory._object_oid(b"commit", payload)
    head = child if state == "EXACT_CHILD" else parent
    committed = expected if head == child else base
    unstaged = state == "COMPLETE_UNSTAGED"
    index = dict(base if unstaged else expected)
    if omit_stage is not None:
        if omit_stage in base:
            index[omit_stage] = base[omit_stage]
        else:
            del index[omit_stage]
    working = {p: ("100644", "0" * 40) for p in modified}
    calls = []

    def git(*args):
        calls.append(args)
        if args in (HEAD, BRANCH_REF):
            value = (head + "\n").encode("ascii")
        elif (args[:2] == ANCESTRY_QUERY and args[2] in (*ANCESTORS, functional.ACTIVATION_BASE, parent)
              and args[3:] == (child,) and parent_headers == [parent]):
            # The synthetic commit has this sole parent. Ask real Git about
            # that parent's graph so a missing protected ancestor still fails.
            value = actual(*args[:-1], parent)
        elif args == ("rev-list", "--parents", "-n", "1", child):
            value = (" ".join([child, *parent_headers]) + "\n").encode("ascii")
        elif args == ("cat-file", "commit", child):
            value = payload
        elif args == ("ls-tree", "-r", "-z", "--full-tree", tree):
            value = inventory(expected)
        elif args[:2] == ("cat-file", "blob") and args[2] in blobs:
            value = blobs[args[2]]
        elif args == INDEX:
            value = inventory(index, index=True)
        elif args == ("ls-files", "-v", "--sparse", "-z"):
            value = b"".join(b"H " + p.encode() + b"\0" for p in sorted(index))
        elif args == FLAGS:
            value = b"".join(
                p.encode() + b"\0  ctime: 0:0\n  mtime: 0:0\n"
                b"  dev: 0\tino: 0\n  uid: 0\tgid: 0\n  size: 1\tflags: 0\n"
                for p in sorted(index))
        elif args == UNTRACKED:
            value = b"".join(p.encode() + b"\0" for p in sorted(added - index.keys()))
        elif args == memory.RAW:
            value = delta(index, working, modified) if unstaged else b""
        elif args == memory.RAW + ("--cached",):
            staged = {p for p in index if index[p] != committed.get(p)}
            value = delta(committed, index, staged) if staged else b""
        elif args == memory.RAW + (parent, child):
            value = delta(base, expected, added | modified)
        else:
            value = actual(*args)
        return transform(args, value) if transform else value

    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(legacy, "_git", side_effect=git))
        if not conversation:
            snapshot_commit, snapshot_tree = (
                (successor.PARENT, published) if activation else (functional.ACTIVATION_BASE, qualified)
            )
            preimages = {
                path: memory.verified_fixture_blob(actual, snapshot_commit, snapshot_tree, path)
                for path in (successor.MODIFIED & snapshot_tree.keys()) - raw.keys()
            }
            stack.enter_context(historical_disk(preimages | raw, successor.ADDED))
            stack.enter_context(mock.patch.object(functional, "assert_functional_integrity",
                functional._assert_activation_historical if activation
                else functional._assert_functional_historical))
        yield calls, child


class Phase9FunctionalScopeTests(unittest.TestCase):
    def test_live_checkout_and_raw_predecessor_prefix(self):
        self.assertEqual(len(functional.FUNCTIONAL_ADDED), 24)
        self.assertEqual(len(functional.FUNCTIONAL_MODIFIED), 2)
        self.assertEqual(len(functional.ADDED), 26)
        self.assertEqual(len(functional.MODIFIED), 5)
        self.assertIn(PRESENTATION_TEST, functional.TEST_MODIFIED)
        self.assertTrue(functional.ADDED.isdisjoint(functional.MODIFIED))
        state = phase836.assert_836_integrity()
        self.assertIn(state, memory.STATES)
        memory.assert_live_head(self, state)
        self.assertIsNot(memory.assert_phase9_integrity, memory._assert_phase9_historical)
        raw = memory._git("cat-file", "blob", "cee5236acc374a3017921c5b4093bd98b66a026a")
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "ab8882e583a5e7201d5be63c2dc8eb67e9ec217c480379b873f6e82496a08023")
        self.assertTrue(memory.byok._disk(memory.SELF).startswith(raw))

    def test_exact_topologies_reach_history_index_and_object_proof(self):
        for state in memory.STATES:
            with self.subTest(state=state), candidate(state) as (calls, child):
                self.assertEqual(functional.assert_functional_integrity(), state)
                self.assertIn(INDEX, calls)
                self.assertIn(FLAGS, calls)
                self.assertIn(("cat-file", "commit", functional.PARENT), calls)
                self.assertIn(("cat-file", "tag", memory.B_TAG_OBJECT), calls)
                self.assertIn(memory.RAW + (memory.CHECKPOINT, functional.PARENT), calls)
                self.assertIn(memory.RAW + ("--cached",), calls)
                head = child if state == "EXACT_CHILD" else functional.PARENT
                self.assertEqual([query for query in calls if query[:2] == ANCESTRY_QUERY],
                                 [(*ANCESTRY_QUERY, ancestor, head) for ancestor in ANCESTORS])
                if state != "COMPLETE_UNSTAGED":
                    self.assertEqual(sum(args[:2] == ("cat-file", "blob") for args in calls), 31)
                if state == "EXACT_CHILD":
                    self.assertIn(memory.RAW + (functional.PARENT, child), calls)

    def test_partial_stage_wrong_parent_merge_and_grandchild_refuse(self):
        for target in (functional.SELF, "nayeon/desktop_alpha/application.py", PRESENTATION_TEST):
            with self.subTest(path=target), candidate("EXACT_STAGED", omit_stage=target):
                with self.assertRaisesRegex(AssertionError, "functional partial stage"):
                    memory.assert_phase9_integrity()
        with candidate("EXACT_CHILD") as (_, direct_child):
            self.assertEqual(memory.assert_phase9_integrity(), "EXACT_CHILD")
        for parents in ([memory.CHECKPOINT], [functional.PARENT, memory.CHECKPOINT], [direct_child]):
            with self.subTest(parents=parents), candidate("EXACT_CHILD", parents=parents) as (calls, child):
                with self.assertRaisesRegex(AssertionError, "functional expected a sole direct child"):
                    memory.assert_phase9_integrity()
                self.assertIn(("cat-file", "commit", child), calls)
                self.assertFalse(any(query[:2] == ANCESTRY_QUERY for query in calls))

    def test_branch_history_flags_and_unknown_inventory_fail_causally(self):
        cases = (
            (("branch", "--show-current"), lambda raw: raw.upper(), "Wrong Phase 9 functional"),
            (BRANCH_REF, lambda raw: b"1" * 40 + b"\n", "branch ref and HEAD mismatch"),
            (("cat-file", "commit", functional.PARENT), lambda raw: raw + b"x", "commit object mismatch"),
            (("show", functional.PARENT + ":" + memory.SELF), lambda raw: raw + b"x",
             "Immutable Phase 9 historical fixture blob changed"),
            (("cat-file", "tag", memory.B_TAG_OBJECT), lambda raw: raw + b"x",
             "sealed B annotated object mismatch"),
            ((*ANCESTRY_QUERY, phase837.PROTECTED, functional.PARENT), lambda raw: raw + b"x",
             "^Unexpected Phase 9 functional ancestry output: " + phase837.PROTECTED + "$"),
            (FLAGS, lambda raw: raw.replace(b"flags: 0\n", b"flags: 40000000\n", 1),
             "Unsupported Phase 9 index flags"),
            (UNTRACKED, lambda raw: raw + b"other.py\0", "functional incomplete unstaged candidate"),
            (IGNORED, lambda raw: raw + b"tests/__pycache__/loader.pyc\0", "functional ignored inventory"),
            (UNTRACKED, lambda raw: raw + b"nayeon/Memory/other.py\0", "Aliased 8.37 Git path"),
        )
        for query, poison, error in cases:
            reached = []

            def transform(args, raw):
                if args == query:
                    reached.append(args)
                    changed = poison(raw)
                    self.assertNotEqual(changed, raw)
                    return changed
                return raw

            with self.subTest(query=query, error=error), candidate("COMPLETE_UNSTAGED", transform=transform):
                with self.assertRaisesRegex(AssertionError, error):
                    memory.assert_phase9_integrity()
            self.assertEqual(reached, [query])
        with mock.patch.dict(functional.os.environ, {"GIT_INDEX_FILE": "unreviewed-index"}):
            with self.assertRaisesRegex(AssertionError, "Git environment override"):
                memory.assert_phase9_integrity()

    def test_original_830_frozen_index_refusal_replays_authenticated_predecessor(self):
        from tests.test_phase9_memory_scope_integrity import candidate as historical_candidate
        from tests.test_phase_830_scope_integrity import Phase830ScopeIntegrityTests

        canary = Phase830ScopeIntegrityTests("test_staged_modified_entrypoint_bad_blob_refused")
        with historical_candidate("EXACT_STAGED"):
            canary.test_staged_modified_entrypoint_bad_blob_refused()

    def test_live_frozen_index_refusal_retains_path_through_legacy_route(self):
        self.assertIn(phase836.assert_836_integrity(), memory.STATES)
        actual = legacy._git
        for path, historical_message in (
                ("nayeon/desktop_alpha/window.py", "Frozen 8.37 historical file modified"),
                ("nayeon/desktop_alpha/reply_owner.py", None)):
            reason = "Phase 9 functional frozen commit or index changed: " + path
            reached = []

            def git(*args):
                raw = actual(*args)
                if args != INDEX:
                    return raw
                suffix = b"\t" + path.encode("ascii")
                rows = raw.split(b"\0")
                matches = [i for i, row in enumerate(rows) if row.endswith(suffix)]
                self.assertEqual(len(matches), 1)
                index = matches[0]
                forged = b"100644 " + b"1" * 40 + b" 0" + suffix
                self.assertNotEqual(rows[index], forged)
                rows[index] = forged
                reached.append(args)
                return b"\0".join(rows)

            expected = r"\A" + re.escape(historical_message or reason) + r"\Z"
            with self.subTest(path=path), mock.patch.object(legacy, "_git", side_effect=git):
                with self.assertRaisesRegex(AssertionError, expected) as caught:
                    legacy.assert_830_integrity()
                self.assertEqual(reached, [INDEX])
                error = caught.exception
                if historical_message:
                    error = error.__context__
                    self.assertIsInstance(error, AssertionError)
                    self.assertEqual(str(error), "Frozen BYOK A historical file modified")
                    error = error.__cause__
                self.assertIsInstance(error, AssertionError)
                self.assertEqual(str(error), reason)

    def test_raw_deltas_and_staged_blob_contents_are_checked(self):
        target = "nayeon/desktop_alpha/workspace_window.py"
        oid = memory.prior._blob(memory.byok._disk(target))
        cases = (
            ("COMPLETE_UNSTAGED", lambda args: args == memory.RAW,
             lambda raw: raw.replace(b" M\0", b" R100\0", 1), "Untrusted 8.37 disk delta"),
            ("EXACT_STAGED", lambda args: args == memory.RAW + ("--cached",),
             lambda raw: raw.replace(b" A\0", b" M\0", 1), "raw delta status, mode, path or blob mismatch"),
            ("EXACT_STAGED", lambda args: args == ("cat-file", "blob", oid),
             lambda raw: raw + b"x", "functional Git blob byte mismatch: " + target),
            ("EXACT_CHILD", lambda args: args[:len(memory.RAW) + 1] == memory.RAW + (functional.PARENT,),
             lambda raw: raw.replace(b" M\0", b" R100\0", 1), "raw delta status, mode, path or blob mismatch"),
        )
        for state, match, poison, error in cases:
            reached = []

            def transform(args, raw):
                if match(args):
                    reached.append(args)
                    changed = poison(raw)
                    self.assertNotEqual(changed, raw)
                    return changed
                return raw

            with self.subTest(state=state, error=error), candidate(state, transform=transform):
                with self.assertRaisesRegex(AssertionError, error):
                    memory.assert_phase9_integrity()
            self.assertEqual(len(reached), 1)

    def test_disk_inventory_refuses_empty_alias_and_unsafe_entry_types(self):
        relative = "nayeon/memory/windows_snapshot_store.py"
        target = memory.ROOT / relative
        original = Path.lstat
        for mode, links, attrs, message in (
                (stat.S_IFLNK, 1, 0, "linked or reparse"),
                (stat.S_IFREG, 1, 0x400, "linked or reparse"),
                (stat.S_IFREG, 2, 0, "nonregular or hardlinked")):
            reached = []

            def lstat(path):
                if path == target:
                    reached.append(path)
                    return SimpleNamespace(st_mode=mode, st_nlink=links, st_file_attributes=attrs)
                return original(path)

            with self.subTest(mode=mode, links=links, attrs=attrs), mock.patch.object(Path, "lstat", lstat):
                with self.assertRaisesRegex(AssertionError, message + " disk entry: " + relative):
                    memory.assert_phase9_integrity()
            self.assertEqual(reached, [target])

        iterdir = Path.iterdir
        for name in ("Memory", "empty-untracked-directory"):
            alias = memory.ROOT / "nayeon" / name

            def entries(directory):
                yield from iterdir(directory)
                if directory == alias.parent:
                    yield alias

            def lstat(path):
                if path.name == name and path.parent == alias.parent:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0)
                return original(path)

            with self.subTest(name=name), mock.patch.object(Path, "iterdir", entries), \
                    mock.patch.object(Path, "lstat", lstat):
                with self.assertRaisesRegex(AssertionError, "unexpected disk inventory: nayeon/" + name):
                    memory.assert_phase9_integrity()

    @candidate("COMPLETE_UNSTAGED")
    def test_projection_preserves_entrypoints_and_older_routes_reread_them(self):
        projected = set(functional.MEMORY_SOURCES)
        self.assertEqual(len(projected - memory.MEMORY_SOURCES), 12)
        unknowns = {"NAYEON/memory/management_owner.py", "nayeon/memory/unapproved.py",
                    "nayeon/desktop_alpha/memory_save_window.py.bak", functional.SELF}
        current = set(functional.FUNCTIONAL_MODIFIED)
        self.assertEqual(memory.project_memory_sources(projected | unknowns | current), unknowns | current)
        for project in (legacy.approved_830_scope, legacy.approved_830_files):
            self.assertEqual(project(projected | unknowns), unknowns)
        for path in sorted(current):
            legacy._assert_exact_config_imports(path)

        disk = memory.byok._disk
        for path in sorted(current):
            read = []

            def poison(name):
                raw = disk(name)
                if name == path:
                    read.append(name)
                    return raw + b"\r\n"
                return raw

            for route in (phase836.assert_836_integrity, memory.byok.historical.assert_byok_integrity,
                          lambda: legacy.approved_830_files(projected)):
                with self.subTest(path=path, route=route), mock.patch.object(memory.byok, "_disk", poison):
                    with self.assertRaisesRegex(AssertionError, "functional candidate byte mismatch: " + re.escape(path)):
                        route()
            self.assertEqual(read, [path] * 3)

    def test_repin_cannot_replace_the_original_verifier_prefix(self):
        with candidate("COMPLETE_UNSTAGED"):
            disk = memory.byok._disk
            modified = b"# altered original verifier\n" + disk(memory.SELF)
            pin = hashlib.sha256(modified).hexdigest()

            def substituted(path):
                return modified if path == memory.SELF else disk(path)

            with mock.patch.dict(functional.TEST_SHA256, {memory.SELF: pin}), \
                    mock.patch.object(memory.byok, "_disk", substituted):
                with self.assertRaisesRegex(AssertionError, "integrity predecessor source prefix mismatch"):
                    memory.assert_phase9_integrity()

    def test_normalized_self_pin_checks_its_literal_and_all_other_raw_bytes(self):
        qualified = memory._tree(functional.ACTIVATION_BASE_TREE)
        raw = memory.verified_fixture_blob(memory._git, functional.ACTIVATION_BASE, qualified, functional.SELF)
        pin = functional.TEST_SHA256[functional.SELF]
        marker = functional.SELF_PIN.search(raw)
        self.assertEqual(marker[2], pin.encode("ascii"))
        functional._check_pin(functional.SELF, raw, pin)
        zeroed = raw[:marker.start(2)] + b"0" * 64 + raw[marker.end(2):]
        for tampered in (zeroed, raw + marker[0] + b"\n"):
            with self.assertRaisesRegex(AssertionError, "self pin literal mismatch"):
                functional._check_pin(functional.SELF, tampered, pin)
        with self.assertRaisesRegex(AssertionError, "functional candidate byte mismatch"):
            functional._check_pin(functional.SELF, raw + b"\r\n", pin)

    def test_presentation_view_scan_rejects_real_consumers_with_a_local_view(self):
        boundary = presentation.PresentationViewBoundaryTests()
        relative = "nayeon/desktop_alpha/memory_application_composition.py"
        local = b"def show_window():\n    view = object()\n    return view\n"
        boundary._assert_live_view_source(relative, local, local_view_lines={2, 3})
        cases = (
            (b"import nayeon.config.view as projector\n", "nayeon.config.view"),
            (b"from nayeon.config.view import PresentationConfigurationView as Projector\n",
             "nayeon.config.view"),
            (b"from nayeon.config import view as projector\n", "nayeon.config.view"),
            (b"import nayeon.config as view\n", "view"),
            (b"from nayeon.config import *\n", r"\*"),
            (b"import nayeon as package\npackage.config.view\n", "Presentation view reference"),
            (b"from nayeon import config as cfg\ncfg.view\n", "Presentation view reference"),
            (b"import nayeon.config as cfg\ncfg.view\n", "Presentation view reference"),
            (b"module.PresentationConfigurationView\n", "Presentation view reference"),
            (b"project = module.presentation_configuration_view\n", "Presentation view reference"),
            (b"getattr(cfg, 'view')\n", "view"),
            (b"import_module('nayeon.config.view')\n", "nayeon.config.view"),
            (b"import_module('.view', 'nayeon.config')\n", r"\.view"),
            (b"view = unrelated\n", "view"),
        )
        for source, error in cases:
            with self.subTest(source=source), self.assertRaisesRegex(AssertionError, error):
                boundary._assert_live_view_source(relative, local + source, local_view_lines={2, 3})

    def test_presentation_view_exception_refuses_unproved_successor(self):
        boundary = presentation.PresentationViewBoundaryTests()
        for state in (None, True, "EXACT_CHILD "):
            with self.subTest(state=state), mock.patch.object(
                    functional, "assert_functional_integrity", return_value=state) as proof, \
                    mock.patch.object(boundary, "_assert_live_view_source") as scan:
                with self.assertRaisesRegex(AssertionError, "Unadmitted Phase 9 presentation view exception"):
                    boundary.test_view_has_zero_production_consumers()
                proof.assert_called_once_with()
                scan.assert_not_called()

    @candidate("COMPLETE_UNSTAGED")
    def test_presentation_view_exception_refuses_changed_bytes_and_unknown_path(self):
        boundary = presentation.PresentationViewBoundaryTests()
        relative = "nayeon/memory/windows_journal_protection.py"
        disk = memory.byok._disk
        reads = []

        def changed(path):
            raw = disk(path)
            if path == relative:
                reads.append(path)
                return raw + b"\nfrom nayeon.config import view as projector\n"
            return raw

        with mock.patch.object(memory.byok, "_disk", side_effect=changed):
            with self.assertRaisesRegex(AssertionError, "functional candidate byte mismatch: " + re.escape(relative)):
                boundary.test_view_has_zero_production_consumers()
        self.assertEqual(reads, [relative])

        unknown = "nayeon/memory/unapproved_journal_protection.py"
        with self.assertRaisesRegex(AssertionError, "'view' unexpectedly found.*" + re.escape(unknown)):
            boundary._assert_live_view_source(unknown, disk(relative))


class Phase9ActivationScopeTests(unittest.TestCase):
    def test_live_and_exact_successor_topologies(self):
        live = memory.assert_phase9_integrity()
        self.assertIn(live, memory.STATES)
        memory.assert_live_head(self, live)
        for state in memory.STATES:
            with self.subTest(state=state), candidate(state, activation=True) as (calls, child):
                self.assertEqual(phase836.assert_836_integrity(), state)
                self.assertIn(("cat-file", "commit", functional.ACTIVATION_BASE), calls)
                self.assertIn(("ls-tree", "-r", "-z", "--full-tree", functional.ACTIVATION_BASE_TREE), calls)
                self.assertIn(memory.RAW + (functional.PARENT, functional.ACTIVATION_BASE), calls)
                self.assertIn(INDEX, calls)
                self.assertIn(FLAGS, calls)
                self.assertIn(memory.RAW + ("--cached",), calls)
                head = child if state == "EXACT_CHILD" else functional.ACTIVATION_BASE
                self.assertEqual([query for query in calls if query[:2] == ANCESTRY_QUERY],
                                 [(*ANCESTRY_QUERY, ancestor, head) for ancestor in
                                  (*ANCESTORS, functional.ACTIVATION_BASE)])
                if state != "COMPLETE_UNSTAGED":
                    self.assertEqual(sum(args[:2] == ("cat-file", "blob") for args in calls), 6)
                if state == "EXACT_CHILD":
                    self.assertIn(memory.RAW + (functional.ACTIVATION_BASE, child), calls)

    def test_successor_partial_stage_wrong_parent_merge_and_grandchild_refuse(self):
        with candidate("EXACT_STAGED", activation=True, omit_stage=functional.SELF):
            with self.assertRaisesRegex(AssertionError, "activation partial stage"):
                memory.assert_phase9_integrity()
        with candidate("EXACT_CHILD", activation=True) as (_, child):
            self.assertEqual(memory.assert_phase9_integrity(), "EXACT_CHILD")
        for parents in ([functional.PARENT], [functional.ACTIVATION_BASE, functional.PARENT], [child]):
            with self.subTest(parents=parents), candidate("EXACT_CHILD", activation=True,
                                                         parents=parents) as (calls, bad_child):
                with self.assertRaisesRegex(AssertionError, "activation expected a sole direct child"):
                    memory.assert_phase9_integrity()
                self.assertIn(("cat-file", "commit", bad_child), calls)
                self.assertFalse(any(query[:2] == ANCESTRY_QUERY for query in calls))

    def test_successor_inventory_and_git_objects_reject_tampering(self):
        base = functional.ACTIVATION_BASE
        source = functional.ACTIVATION_SOURCE
        oid = memory.prior._blob(memory.byok._disk(source))
        cases = (
            ("COMPLETE_UNSTAGED", ("cat-file", "commit", base), b"x", "commit object mismatch"),
            ("COMPLETE_UNSTAGED", ("show", base + ":" + functional.SELF), b"x",
             "Immutable Phase 9 historical fixture blob changed"),
            ("COMPLETE_UNSTAGED", UNTRACKED, b"extra.py\0", "activation unexpected Git inventory"),
            ("COMPLETE_UNSTAGED", UNTRACKED, b"nayeon/Memory/alias.py\0", "Aliased 8.37 Git path"),
            ("COMPLETE_UNSTAGED", IGNORED, b"tests/__pycache__/loader.pyc\0", "activation unexpected Git inventory"),
            ("EXACT_STAGED", ("cat-file", "blob", oid), b"x", "activation Git blob byte mismatch"),
        )
        for state, query, suffix, message in cases:
            reached = []

            def corrupt(args, raw):
                if args == query:
                    reached.append(args)
                    return raw + suffix
                return raw

            with self.subTest(query=query, suffix=suffix), candidate(state, activation=True, transform=corrupt):
                with self.assertRaisesRegex(AssertionError, message):
                    memory.assert_phase9_integrity()
            self.assertEqual(reached, [query])

    def test_successor_raw_deltas_reject_rename_status(self):
        for state in memory.STATES:
            reached = []

            def corrupt(args, raw):
                if state == "EXACT_CHILD":
                    match = (args[:-1] == memory.RAW + (functional.ACTIVATION_BASE,))
                else:
                    query = memory.RAW if state == "COMPLETE_UNSTAGED" else memory.RAW + ("--cached",)
                    match = args == query
                if match:
                    reached.append(args)
                    self.assertIn(b" M\0", raw)
                    return raw.replace(b" M\0", b" R100\0", 1)
                return raw

            message = "Untrusted 8.37 disk delta" if state == "COMPLETE_UNSTAGED" else "raw delta status"
            with self.subTest(state=state), candidate(state, activation=True, transform=corrupt):
                with self.assertRaisesRegex(AssertionError, message):
                    memory.assert_phase9_integrity()
            self.assertEqual(len(reached), 1)

    @candidate("COMPLETE_UNSTAGED", activation=True)
    def test_even_a_repin_cannot_replace_either_original_prefix(self):
        disk = memory.byok._disk
        for target in (functional.SELF, memory.SELF):
            changed = b"# replaced historical witness\n" + disk(target)
            if target == functional.SELF:
                start, end = functional._ACTIVATION_SELF_PIN.search(changed).span(1)
                pin = hashlib.sha256(changed[:start] + b"0" * 64 + changed[end:]).hexdigest()
                changed = changed[:start] + pin.encode("ascii") + changed[end:]
            else:
                pin = hashlib.sha256(changed).hexdigest()
            with self.subTest(target=target), mock.patch.dict(functional.ACTIVATION_SHA256, {target: pin}), \
                    mock.patch.object(memory.byok, "_disk", side_effect=lambda path:
                                      changed if path == target else disk(path)):
                with self.assertRaisesRegex(AssertionError, "activation verifier prefix mismatch: " + re.escape(target)):
                    memory.assert_phase9_integrity()

    @candidate("COMPLETE_UNSTAGED", activation=True)
    def test_successor_self_pin_checks_literal_and_rejects_duplicates(self):
        raw = memory.byok._disk(functional.SELF)
        functional._check_activation_pin(functional.SELF, raw)
        marker = functional._ACTIVATION_SELF_PIN.search(raw)
        start, end = marker.span(1)
        for bad in (raw[:start] + b"0" * 64 + raw[end:], raw + b"\n" + marker[0] + b"\n"):
            with self.assertRaisesRegex(AssertionError, "activation self pin literal mismatch"):
                functional._check_activation_pin(functional.SELF, bad)
        with self.assertRaisesRegex(AssertionError, "activation candidate byte mismatch"):
            functional._check_activation_pin(functional.SELF, raw + b"\r\n")

    @candidate("COMPLETE_UNSTAGED", activation=True)
    def test_presentation_scan_rejects_invalid_successor_source_before_using_legacy_exception(self):
        boundary = presentation.PresentationViewBoundaryTests()
        disk = memory.byok._disk
        source = functional.ACTIVATION_SOURCE
        reads = []

        def changed(path):
            raw = disk(path)
            if path == source:
                reads.append(path)
                if len(reads) == 2:
                    return raw + b"\nfrom nayeon.config import view as projector\n"
            return raw

        with mock.patch.object(memory.byok, "_disk", changed):
            with self.assertRaisesRegex(AssertionError, "activation candidate byte mismatch: " + re.escape(source)):
                boundary.test_view_has_zero_production_consumers()
        self.assertEqual(reads, [source, source])


if __name__ == "__main__":
    unittest.main()
