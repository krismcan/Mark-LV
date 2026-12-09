"""Read-only live and causal controls for the exact Phase 9 test candidate."""
from contextlib import contextmanager, ExitStack
import hashlib
import re
import stat
import unittest
from pathlib import Path
from unittest import mock

from tests import phase9_conversation_scope_migration as successor
from tests import phase9_functional_scope_migration as functional
from tests import phase9_memory_scope_migration as memory
from tests import phase_8_30_scope_migration as legacy
from tests import phase_8_36_scope_migration as phase836
from tests import test_presentation_configuration_view as presentation
from tests import phase_8_37_scope_migration as phase837
from tests.test_phase8_byok_b_scope_integrity import delta, inventory

BRANCH_QUERY = ("branch", "--show-current")
HEAD_QUERY = ("rev-parse", "HEAD")
INDEX_QUERY = ("ls-files", "--stage", "-z")
UNTRACKED_QUERY = ("ls-files", "--others", "--exclude-standard", "-z")
IGNORED_QUERY = ("ls-files", "--others", "--ignored", "--exclude-standard", "-z")
FLAG_QUERY = ("ls-files", "--debug", "--sparse", "-z")


@contextmanager
def historical_disk(preimages, additions):
    """Expose only authenticated overrides and hide only named later additions."""
    disk, frozen = memory.byok._disk, memory.prior._frozen
    iterdir, rglob, read_bytes = Path.iterdir, Path.rglob, Path.read_bytes
    later = {memory.ROOT / path for path in additions}
    by_path = {memory.ROOT / path: data for path, data in preimages.items()}
    with mock.patch.object(memory.byok, "_disk", side_effect=lambda path:
                           preimages[path] if path in preimages else disk(path)), \
            mock.patch.object(memory.prior, "_frozen", side_effect=lambda path:
                              preimages[path] if path in preimages else frozen(path)), \
            mock.patch.object(Path, "iterdir", lambda directory:
                              (entry for entry in iterdir(directory) if entry not in later)), \
            mock.patch.object(Path, "rglob", lambda directory, *args, **kwargs:
                              (entry for entry in rglob(directory, *args, **kwargs) if entry not in later)), \
            mock.patch.object(Path, "read_bytes", lambda path:
                              by_path[path] if path in by_path else read_bytes(path)):
        yield


@contextmanager
def candidate(state, *, change=None, partial=False, parents=None):
    """Replay 49fb + the original 25 approved bytes from the verified d0e52 tree."""
    actual = legacy._git
    expected = functional._parent_tree()
    base = memory._tree(memory.DEVELOPMENT[-1][1])
    preimages = {
        path: memory.verified_fixture_blob(actual, functional.PARENT, expected, path)
        for path in functional.MODIFIED | (successor.MODIFIED & expected.keys())
    }
    with historical_disk({}, successor.ADDED):
        memory._disk_inventory(expected.keys() | functional.ADDED)
    tree = memory._tree_oid(expected)
    parent_headers = [memory.CHECKPOINT] if parents is None else parents
    payload = (f"tree {tree}\n" + "".join(f"parent {p}\n" for p in parent_headers)
               + "author Fixture <fixture@example.invalid> 0 +0000\n"
                 "committer Fixture <fixture@example.invalid> 0 +0000\n\n"
                 "Synthetic Phase 9 candidate\n").encode("ascii")
    # The positive child is the actual d0e52 object. Only wrong-parent cases
    # need a synthetic object, and it must still pass the real object hash check.
    child = functional.PARENT if parents is None else memory._object_oid(b"commit", payload)
    head = child if state == "EXACT_CHILD" else memory.CHECKPOINT
    committed = expected if head == child else base
    index = dict(base if state == "COMPLETE_UNSTAGED" else expected)
    if partial:
        index[memory.byok.SELF] = base[memory.byok.SELF]
    unstaged = state == "COMPLETE_UNSTAGED"
    working = {p: ("100644", "0" * 40) for p in memory.MODIFIED}
    calls = []

    def git(*args):
        calls.append(args)
        if args == HEAD_QUERY:
            value = (head + "\n").encode("ascii")
        elif (parents is not None and args[:2] == ("merge-base", "--is-ancestor")
              and args[-1] == child):
            actual(*args[:-1], memory.CHECKPOINT)
            value = b""
        elif parents is not None and args == ("cat-file", "commit", child):
            value = payload
        elif parents is not None and args == ("ls-tree", "-r", "-z", "--full-tree", tree):
            value = inventory(expected)
        elif args == INDEX_QUERY:
            value = inventory(index, index=True)
        elif args == ("ls-files", "-v", "--sparse", "-z"):
            value = b"".join(b"H " + p.encode() + b"\0" for p in sorted(index))
        elif args == FLAG_QUERY:
            value = b"".join(
                p.encode() + b"\0  ctime: 0:0\n  mtime: 0:0\n"
                b"  dev: 0\tino: 0\n  uid: 0\tgid: 0\n  size: 1\tflags: 0\n"
                for p in sorted(index))
        elif args == UNTRACKED_QUERY:
            value = b"".join(p.encode() + b"\0" for p in sorted(memory.ADDED - set(index)))
        elif args == memory.RAW:
            value = delta(index, working, memory.MODIFIED) if unstaged else b""
        elif args == memory.RAW + ("--cached",):
            changed = {p for p in index if index[p] != committed.get(p)}
            value = delta(committed, index, changed)
        elif parents is not None and args == memory.RAW + (memory.CHECKPOINT, child):
            value = delta(base, expected, memory.ENVELOPE)
        else:
            value = actual(*args)
        return change(args, value) if change else value

    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(legacy, "_git", side_effect=git))
        stack.enter_context(historical_disk(preimages, functional.ADDED | successor.ADDED))
        stack.enter_context(mock.patch.object(
            memory, "assert_phase9_integrity", memory._assert_phase9_historical))
        stack.enter_context(mock.patch.object(
            memory, "project_memory_sources", memory._project_historical_memory_sources))
        yield calls


class Phase9MemoryScopeTests(unittest.TestCase):
    def test_real_checkout_admits_all_live_historical_routes(self):
        self.assertEqual(len(memory.MEMORY_SOURCES), 8)
        self.assertEqual(len(memory.ENVELOPE), 25)
        self.assertEqual(set(memory.CANDIDATE_SHA256), memory.ENVELOPE)
        self.assertTrue(memory.ADDED.isdisjoint(memory.MODIFIED))
        self.assertEqual(memory.B_TAG_OBJECT, "dab895740b3ab87aeb979a95f84151a9b2c7fe59")
        self.assertEqual(memory.B_COMMIT, "e3612279cb972e68e2487702183d5bf5b8f6c4a1")
        self.assertEqual(memory.B_TREE, "99624a766e864addf5d096bb1a907c85d11401dc")
        state = memory.assert_phase9_integrity()
        self.assertIn(state, memory.STATES)
        self.assertEqual(memory.byok.assert_byok_b_integrity(), state)
        self.assertEqual(memory.byok.historical.assert_byok_integrity(), state)
        self.assertEqual(phase836.assert_836_integrity(), state)
        self.assertEqual(phase837.assert_837_integrity(), state)
        self.assertIsNot(memory.byok.assert_byok_b_integrity, memory.byok._assert_byok_b_historical)
        memory.assert_live_head(self, state)

    def test_all_three_exact_topologies_use_real_history_bytes_and_pins(self):
        for state in memory.STATES:
            with self.subTest(state=state), candidate(state) as calls:
                self.assertEqual(memory.byok.assert_byok_b_integrity(), state)
                self.assertIn(INDEX_QUERY, calls)
                self.assertIn(FLAG_QUERY, calls)
                self.assertIn(memory.RAW + ("--cached",), calls)
                for commit, tree, _ in memory.DEVELOPMENT:
                    self.assertIn(("cat-file", "commit", commit), calls)
                    self.assertIn(("ls-tree", "-r", "-z", "--full-tree", tree), calls)

    def test_partial_index_and_wrong_or_merged_child_are_refused(self):
        with candidate("EXACT_STAGED", partial=True), self.assertRaisesRegex(
                AssertionError, "^Phase 9 partial stage or extra inventory$"):
            memory.byok.assert_byok_b_integrity()
        for parents in ([memory.B_COMMIT], [memory.CHECKPOINT, memory.B_COMMIT]):
            with self.subTest(parents=parents), candidate("EXACT_CHILD", parents=parents):
                with self.assertRaisesRegex(AssertionError, "^Phase 9 expected the sole direct"):
                    memory.byok.assert_byok_b_integrity()

    def test_wrong_branch_seal_development_record_and_index_poison_are_reached(self):
        first_commit, first_tree, _ = memory.DEVELOPMENT[0]
        cases = (
            (BRANCH_QUERY, lambda raw: (memory.BRANCH.upper() + "\n").encode(),
             "Wrong BYOK B product branch"),
            (BRANCH_QUERY, lambda raw: b"\n", "Wrong BYOK B product branch"),
            (("show-ref", "--verify", "--hash", "--", "refs/tags/" + memory.B_TAG),
             lambda raw: b"1" * 40 + b"\n", "Phase 9 sealed B tag ref mismatch"),
            (("cat-file", "tag", memory.B_TAG_OBJECT), lambda raw: raw + b"x",
             "Phase 9 sealed B annotated object mismatch"),
            (("cat-file", "commit", first_commit), lambda raw: raw + b"x",
             "Phase 9 commit object mismatch"),
            (("ls-tree", "-r", "-z", "--full-tree", first_tree),
             lambda raw: raw + b"100644 blob " + b"1" * 40 + b"\tunapproved\0",
             "Phase 9 recursive tree identity mismatch"),
            (UNTRACKED_QUERY, lambda raw: raw + b"extra.py\0",
             "Phase 9 incomplete unstaged candidate"),
            (IGNORED_QUERY, lambda raw: raw + b"tests/__pycache__/loader.pyc\0",
             "Phase 9 ignored inventory"),
            (FLAG_QUERY, lambda raw: raw.replace(b"flags: 0\n", b"flags: 20004000\n", 1),
             "Unsupported Phase 9 index flags"),
            (INDEX_QUERY, lambda raw: raw + b"100644 " + b"1" * 40 + b" 0\tTests/alias.py\0",
             r"Aliased 8\.34 scope root\Z"),
            # The canonical root and distinct leaf leave the directory alias to 8.37.
            (INDEX_QUERY, lambda raw: raw + b"100644 " + b"1" * 40 + b" 0\tnayeon/Memory/alias.py\0",
             r"Aliased 8\.37 Git path\Z"),
            (memory.RAW, lambda raw: raw.replace(b" M\0", b" R100\0", 1),
             "Untrusted 8.37 disk delta"),
        )
        for query, tamper, reason in cases:
            reached = []

            def change(args, raw):
                if args == query:
                    reached.append(args)
                    poisoned = tamper(raw)
                    self.assertNotEqual(poisoned, raw)
                    return poisoned
                return raw

            with self.subTest(query=query, reason=reason), candidate("COMPLETE_UNSTAGED", change=change):
                with self.assertRaisesRegex(AssertionError, "^" + reason):
                    memory.byok.assert_byok_b_integrity()
            self.assertEqual(reached, [query])

    @candidate("COMPLETE_UNSTAGED")
    def test_literal_candidate_bytes_and_frozen_memory_bytes_are_checked_each_time(self):
        data = memory.byok._disk
        frozen = memory.prior._frozen
        target = "nayeon/memory/consent_draft.py"
        self.assertIn(memory.assert_phase9_integrity(), memory.STATES)
        for path in sorted(memory.ENVELOPE | {target}):
            reached = []

            def corrupt(name, reader):
                raw = reader(name)
                if name == path:
                    reached.append(name)
                    return raw + b"tamper"
                return raw

            reason = ("Phase 9 frozen disk bytes modified: " if path == target
                      else "Phase 9 candidate byte mismatch: ")
            with self.subTest(path=path), mock.patch.object(
                    memory.byok, "_disk", side_effect=lambda name: corrupt(name, data)), \
                    mock.patch.object(memory.prior, "_frozen",
                                      side_effect=lambda name: corrupt(name, frozen)):
                with self.assertRaisesRegex(AssertionError, "^" + re.escape(reason + path) + "$"):
                    memory.assert_phase9_integrity()
            self.assertEqual(reached, [path])
        self.assertIn(memory.assert_phase9_integrity(), memory.STATES)

    def test_self_pin_normalizes_only_the_literal_digest_bytes(self):
        literal = b"a" * 64
        prefix = b"\xff\r\n" + literal + b'\n    "tests/phase9_memory_scope_migration.py": "'
        suffix = b'",\n\t' + literal + b"\x00\r\n"
        raw = prefix + literal + suffix
        expected = hashlib.sha256(prefix + b"0" * 64 + suffix).hexdigest()
        self.assertEqual(memory._digest(memory.SELF, raw), expected)

    @candidate("COMPLETE_UNSTAGED")
    def test_self_pin_checks_its_literal_and_rejects_duplicate_or_newline_change(self):
        raw = memory.byok._disk(memory.SELF)
        match = memory.SELF_PIN.search(raw)
        pin = memory.CANDIDATE_SHA256[memory.SELF]
        self.assertEqual(match[2], pin.encode("ascii"))
        self.assertEqual(memory._digest(memory.SELF, raw), pin)
        with self.assertRaisesRegex(AssertionError, "single self pin"):
            memory._digest(memory.SELF, raw + match[0] + b"\n")
        self.assertNotEqual(memory._digest(memory.SELF, raw + b"\r\n"), pin)
        altered = raw[:match.start(2)] + b"0" * 64 + raw[match.end(2):]
        self.assertEqual(memory._digest(memory.SELF, altered), pin)
        real = memory.byok._disk
        with mock.patch.object(memory.byok, "_disk",
                               side_effect=lambda p: altered if p == memory.SELF else real(p)):
            with self.assertRaisesRegex(AssertionError, "^Phase 9 candidate byte mismatch"):
                memory.assert_phase9_integrity()

    @candidate("COMPLETE_UNSTAGED")
    def test_links_are_inspected_before_disk_contents(self):
        target = memory.ROOT / "nayeon/memory"
        original = Path.lstat
        seen = []

        def linked(path):
            if path == target:
                seen.append(path)
                return mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return original(path)

        with mock.patch.object(Path, "lstat", linked), self.assertRaisesRegex(
                AssertionError, "^Phase 9 linked or reparse disk entry: nayeon/memory$"):
            memory.assert_phase9_integrity()
        self.assertEqual(seen, [target])

    @candidate("COMPLETE_UNSTAGED")
    def test_older_projections_keep_unknowns_and_require_fresh_complete_proof(self):
        paths = set(memory.MEMORY_SOURCES)
        extras = {"nayeon/memory/unreviewed.py", "NAYEON/memory/contracts.py",
                  "nayeon/memory/contracts.py.bak"}
        for project in (legacy.approved_830_scope, legacy.approved_830_files):
            with self.subTest(project=project), mock.patch.object(
                    memory, "assert_phase9_integrity", wraps=memory.assert_phase9_integrity) as proof:
                self.assertEqual(project(paths | extras), extras)
                self.assertEqual(proof.call_args_list, [mock.call(), mock.call()])
            original = memory.prior._frozen
            reached = []

            def tampered(path):
                raw = original(path)
                if path == "nayeon/memory/contracts.py":
                    reached.append(path)
                    return raw + b"changed"
                return raw

            with mock.patch.object(memory.prior, "_frozen", side_effect=tampered):
                with self.assertRaisesRegex(AssertionError, "^Phase 9 frozen disk bytes modified"):
                    project(paths)
            self.assertEqual(reached, ["nayeon/memory/contracts.py"])

    def test_projection_and_branch_assertion_refuse_unproven_success(self):
        for false_state in (None, True, "EXACT_CHILD ", "UNREVIEWED"):
            with self.subTest(state=false_state), mock.patch.object(
                    memory, "assert_phase9_integrity", return_value=false_state) as proof:
                with self.assertRaisesRegex(AssertionError, "^Unadmitted Phase 9 Memory projection$"):
                    memory.project_memory_sources(set(memory.MEMORY_SOURCES))
                with self.assertRaises(AssertionError):
                    memory.assert_checkpoint_branch(self, memory.BRANCH)
                self.assertEqual(proof.call_args_list, [mock.call(), mock.call()])
        with mock.patch.object(memory, "assert_phase9_integrity",
                               side_effect=AssertionError("causal refusal")) as proof:
            memory.assert_checkpoint_branch(self, memory.PRODUCT_BRANCH)
            with self.assertRaises(AssertionError):
                memory.assert_checkpoint_branch(self, memory.BRANCH + "-other")
            proof.assert_not_called()
            with self.assertRaisesRegex(AssertionError, "^causal refusal$"):
                memory.assert_checkpoint_branch(self, memory.BRANCH)

    @candidate("COMPLETE_UNSTAGED")
    def test_original_presentation_view_boundary_replays_authenticated_sources(self):
        predecessor = memory._tree(functional.PARENT_TREE)
        view_test = "tests/test_presentation_configuration_view.py"
        preimage = memory.verified_fixture_blob(memory._git, functional.PARENT, predecessor, view_test)
        self.assertEqual(memory.byok._disk(view_test), preimage)
        self.assertEqual(hashlib.sha256(preimage).hexdigest(), memory.CANDIDATE_SHA256[view_test])
        published = memory._tree(successor.PARENT_TREE)
        live = memory.verified_fixture_blob(memory._git, successor.PARENT, published, view_test)
        self.assertNotEqual(live, preimage)

        root = memory.ROOT / "nayeon"
        sources = {memory.ROOT / path: path for path in predecessor
                   if path.startswith("nayeon/") and path.endswith(".py")}
        seen = set()
        rglob, read_text = Path.rglob, Path.read_text

        def historical_paths(directory, pattern, *args, **kwargs):
            if directory == root and pattern == "*.py":
                return iter(sources)
            return rglob(directory, pattern, *args, **kwargs)

        def historical_source(path, *args, **kwargs):
            if path in sources:
                relative = sources[path]
                seen.add(relative)
                raw = memory.verified_fixture_blob(memory._git, functional.PARENT, predecessor, relative)
                return raw.decode("utf-8")
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "rglob", historical_paths), \
                mock.patch.object(Path, "read_text", historical_source):
            presentation.PresentationViewBoundaryTests().assert_no_references(
                {"view", "nayeon.config.view", "PresentationConfigurationView",
                 "presentation_configuration_view"}, {"nayeon/config/view.py"})
        self.assertEqual(seen, set(sources.values()) - {"nayeon/config/view.py"})


if __name__ == "__main__":
    unittest.main()
