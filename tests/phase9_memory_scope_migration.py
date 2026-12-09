"""Read-only exact Phase 9 development candidate proof for historical tests."""
from pathlib import Path, PurePosixPath
import hashlib
import re
import stat

from tests import phase8_byok_b_scope_migration as byok
from tests import phase_8_30_scope_migration as legacy

BRANCH = "personal-memory-offline-development-20261127"
PRODUCT_BRANCH = "nayeon-v1"
STATES = ("COMPLETE_UNSTAGED", "EXACT_STAGED", "EXACT_CHILD")
B_TAG = "nayeon-v1-phase8-byok-first-run-connection-ui-fake-only-01"
B_TAG_OBJECT = "dab895740b3ab87aeb979a95f84151a9b2c7fe59"
B_COMMIT = "e3612279cb972e68e2487702183d5bf5b8f6c4a1"
B_TREE = "99624a766e864addf5d096bb1a907c85d11401dc"
DEVELOPMENT = (
    ("1eaff1ee8527b21c61931ddb2011cb73560cbbbd",
     "7c44a29bc0aef75d5fe4ff87e990c6f787aac705", frozenset({
         "nayeon/memory/__init__.py",
         "nayeon/memory/contracts.py",
         "nayeon/memory/lifecycle.py",
         "nayeon/memory/retrieval.py",
         "nayeon/memory/storage_snapshot.py",
         "tests/test_personal_memory_lifecycle.py",
         "tests/test_personal_memory_retrieval.py",
         "tests/test_personal_memory_storage_snapshot.py",
         "tests/test_phase9_memory_contracts.py",
     })),
    ("cc3ed4a0057961d017c7f2605f18437a6f5a0318",
     "060ff62a9f7f9847c4cdce19bbc40dab5693f6b8", frozenset({
         "nayeon/memory/offline_composition.py",
         "tests/test_personal_memory_offline_composition.py",
     })),
    ("b593495d819a2b35c8120d70f50ad5625d2577ca",
     "6807628aed4e9a723d325d393efeced8925b10d3", frozenset({
         "nayeon/memory/snapshot_codec.py",
         "tests/test_personal_memory_snapshot_codec.py",
     })),
    ("49fb2aed1c58061beb32f1cc866eef18a1975b5c",
     "5673ba4c4f2272588d43b42aba39c020b5c063a6", frozenset({
         "nayeon/memory/consent_draft.py",
         "tests/test_personal_memory_consent_draft.py",
     })),
)
CHECKPOINT = "49fb2aed1c58061beb32f1cc866eef18a1975b5c"
MEMORY_SOURCES = frozenset({
    "nayeon/memory/__init__.py",
    "nayeon/memory/consent_draft.py",
    "nayeon/memory/contracts.py",
    "nayeon/memory/lifecycle.py",
    "nayeon/memory/offline_composition.py",
    "nayeon/memory/retrieval.py",
    "nayeon/memory/snapshot_codec.py",
    "nayeon/memory/storage_snapshot.py",
})
ADDED = frozenset({
    "tests/phase9_memory_scope_migration.py",
    "tests/test_phase9_memory_scope_integrity.py",
})
MODIFIED = frozenset({
    "tests/phase8_byok_b_scope_migration.py",
    "tests/phase_8_30_scope_migration.py",
    "tests/test_bound_credential_lifecycle.py",
    "tests/test_computer_control_v1_freeze.py",
    "tests/test_connection_reconciliation.py",
    "tests/test_credential_onboarding_composition.py",
    "tests/test_openai_canonical_client.py",
    "tests/test_phase8_byok_b_scope_integrity.py",
    "tests/test_phase8_byok_scope_integrity.py",
    "tests/test_phase_832_scope_integrity.py",
    "tests/test_phase_833_scope_integrity.py",
    "tests/test_phase_834_scope_integrity.py",
    "tests/test_phase_836_scope_integrity.py",
    "tests/test_phase_837_scope_integrity.py",
    "tests/test_presentation_configuration_bootstrap.py",
    "tests/test_presentation_configuration_persistence.py",
    "tests/test_presentation_configuration_service.py",
    "tests/test_presentation_configuration_view.py",
    "tests/test_presentation_identity_contracts.py",
    "tests/test_provider_connection_composition.py",
    "tests/test_provider_connection_service.py",
    "tests/test_provider_connection_startup.py",
    "tests/test_windows_credential_backend.py",
})
ENVELOPE = ADDED | MODIFIED
SELF = "tests/phase9_memory_scope_migration.py"
SELF_PIN = re.compile(rb'^    ("tests/phase9_memory_scope_migration.py": ")([0-9a-f]{64})(",)$',
                      re.MULTILINE)
CANDIDATE_SHA256 = {
    "tests/phase8_byok_b_scope_migration.py": "73498114e929a448ace0464522341a07b1ad235d03833cd6f23ec54e07282fb9",
    "tests/phase9_memory_scope_migration.py": "7aeb7c5bf6e536a2d2727a30f62ed402c2af440ec33d6fa369f7a20601ab83f4",
    "tests/phase_8_30_scope_migration.py": "b9f0b05652cdadb7685d1465c54fe55f5f8335b98cd55d2a03aa5a2126f5fcd5",
    "tests/test_bound_credential_lifecycle.py": "30584905a9506bacb059253a7a8368af8f0fbc0db72693d43fe3747afced178a",
    "tests/test_computer_control_v1_freeze.py": "62d778c5e92f1fc9a9fa1a2d90c8ac68ccbf507c1b8ef862d8104dd69d017df1",
    "tests/test_connection_reconciliation.py": "b80567ecd24ce1c639fd7cdd31873f4a38aaa47d40d890df7bc75166a82e9f14",
    "tests/test_credential_onboarding_composition.py": "571d3bedefb1824b196bb9c9fc6207663e0801bf5b18a0e38393c2d901ba66fa",
    "tests/test_openai_canonical_client.py": "4fc7ae021c3272b7db231c87e2a96feedd3d27ec752e32f669a2d71198946fa0",
    "tests/test_phase8_byok_b_scope_integrity.py": "f7d7ba1013b56dd157e144ca43cb9ca3a22ff38b0fc4d4acd7788be1f1202850",
    "tests/test_phase8_byok_scope_integrity.py": "8c130a98f6adc5a571116d5f1df8153ec446f3290b8360c0bd768c7b2f029bdb",
    "tests/test_phase9_memory_scope_integrity.py": "d9a1a30264c6afe885c024a487adfcf3fba0eac24e45a067475462ad2af037eb",
    "tests/test_phase_832_scope_integrity.py": "b26ce64beea5390ef7a4e2a74c480fefe97189ae0a637ed193d68a58a4cbffb3",
    "tests/test_phase_833_scope_integrity.py": "8bda8609bdb0157b96f93df702b85f4e2830acea67acca65dd913b2fb67f4d86",
    "tests/test_phase_834_scope_integrity.py": "c70e1e731b5d75ec89aaae19f877901a5d68bb09b7e2777b14adac3ae96f7aed",
    "tests/test_phase_836_scope_integrity.py": "9c3b1d7d4129c1977ae05606d7275dfd7c01506b12e1934ec2ce9462a26d5920",
    "tests/test_phase_837_scope_integrity.py": "ab49c5e7802a4ef15bc532e62aba4fc15edde07d0e4086dd099da70bfc1461de",
    "tests/test_presentation_configuration_bootstrap.py": "5396aa30535dfac40826a6ca07a8f59967eff3bdb53ca4b64a3b974cd9e43017",
    "tests/test_presentation_configuration_persistence.py": "8ffc54997e45205c84908b4b1e7633f803b68f0e12d5ba4ff6f20a8c39d9b92d",
    "tests/test_presentation_configuration_service.py": "bc19dbac9c8fa8a3a23f90cdb12b0f43bd9c76de581a37c89d7d7188fa4e88f7",
    "tests/test_presentation_configuration_view.py": "e36dc8ad11162f086bb1ddcda1fdd5c7a7028263a2efe92b70e75e8aca8331df",
    "tests/test_presentation_identity_contracts.py": "c1b4830bf3e3e78c06a5da4db532698cd78aac50c4b9915de42311bc794dda2a",
    "tests/test_provider_connection_composition.py": "56c484721d9672b13bf998f27e976bfdfc8398ad39d2905e2f49c7b1d469395b",
    "tests/test_provider_connection_service.py": "be6ed7bb67b6db11097b842cb1355a43cb25a25d0ded84b9910bb7e0e85ce964",
    "tests/test_provider_connection_startup.py": "134580b68f62d009bb204e32e22f869f209d095b78029c42ddee831f01c796cb",
    "tests/test_windows_credential_backend.py": "ca0defe6bb8d9568700670a050019922dbfd6d73c597d903cfb8912a13b76b8a",
}
RAW = ("diff", "--no-renames", "--raw", "--no-abbrev", "-z")
prior = byok.prior
ROOT = byok.ROOT


def _git(*args):
    return byok._git(*args)


def _object_oid(kind, data):
    header = kind + b" " + str(len(data)).encode("ascii") + b"\0"
    return hashlib.sha1(header + data).hexdigest()


def _commit(commit):
    raw = _git("cat-file", "commit", commit)
    if _object_oid(b"commit", raw) != commit:
        raise AssertionError("Phase 9 commit object mismatch")
    headers = raw.split(b"\n\n", 1)[0].splitlines()
    trees = [line[5:].decode("ascii") for line in headers if line.startswith(b"tree ")]
    parents = [line[7:].decode("ascii") for line in headers if line.startswith(b"parent ")]
    if len(trees) != 1 or any(not byok.HEX40.fullmatch(oid) for oid in trees + parents):
        raise AssertionError("Malformed Phase 9 commit headers")
    return trees[0], parents


def _tree(tree_oid):
    """Bind the entire recursive inventory to its raw Git tree object."""
    entries = prior._inventory(_git("ls-tree", "-r", "-z", "--full-tree", tree_oid))
    if _tree_oid(entries) != tree_oid:
        raise AssertionError("Phase 9 recursive tree identity mismatch")
    return entries


def _tree_oid(entries):
    directories = {"": {}}
    for path, (mode, oid) in entries.items():
        parent = ""
        parts = path.split("/")
        for component in parts[:-1]:
            directory = parent + "/" + component if parent else component
            directories[parent].setdefault(component, directory)
            if directories[parent][component] != directory:
                raise AssertionError("Phase 9 tree file and directory collision")
            directories.setdefault(directory, {})
            parent = directory
        if parts[-1] in directories[parent]:
            raise AssertionError("Phase 9 tree file and directory collision")
        directories[parent][parts[-1]] = (mode, oid)
    oids = {}
    for directory, children in reversed(tuple(directories.items())):
        rows = []
        for name, ref in children.items():
            encoded = name.encode("utf-8")
            if isinstance(ref, str):
                rows.append((encoded + b"/", b"40000 " + encoded + b"\0"
                             + bytes.fromhex(oids[ref])))
            else:
                mode, oid = ref
                rows.append((encoded, mode.encode("ascii") + b" " + encoded + b"\0"
                             + bytes.fromhex(oid)))
        oids[directory] = _object_oid(b"tree", b"".join(row for _, row in sorted(rows)))
    return oids[""]


def _raw_delta(raw, before, after, added, modified):
    expected = {}
    for path in added | modified:
        old_mode, old_oid = before.get(path, ("000000", "0" * 40))
        new_mode, new_oid = after[path]
        change = "A" if path in added else "M"
        expected[path.encode("utf-8")] = (
            f":{old_mode} {new_mode} {old_oid} {new_oid} {change}".encode("ascii"))
    records = raw.split(b"\0")
    if len(records) != 2 * len(expected) + 1 or records[-1] != b"":
        raise AssertionError("Phase 9 incomplete raw delta")
    for meta, path in zip(records[:-1:2], records[1:-1:2]):
        if expected.pop(path, None) != meta:
            raise AssertionError("Phase 9 raw delta status, mode, path or blob mismatch")


def _sealed_b_tree():
    if byok._oid("show-ref", "--verify", "--hash", "--", "refs/tags/" + B_TAG) != B_TAG_OBJECT:
        raise AssertionError("Phase 9 sealed B tag ref mismatch")
    tag = _git("cat-file", "tag", B_TAG_OBJECT)
    tag_headers = f"object {B_COMMIT}\ntype commit\ntag {B_TAG}\n".encode("ascii")
    if (_object_oid(b"tag", tag) != B_TAG_OBJECT or not tag.startswith(tag_headers)
            or byok._oid("rev-parse", "--verify", "--end-of-options", B_TAG_OBJECT + "^{}")
            != B_COMMIT):
        raise AssertionError("Phase 9 sealed B annotated object mismatch")
    if _commit(B_COMMIT) != (B_TREE, [byok.PARENT]):
        raise AssertionError("Phase 9 sealed B tree or single parent mismatch")
    baseline = byok._parent_tree()
    sealed = _tree(B_TREE)
    if (len(byok.ADDED) != 7 or len(byok.MODIFIED) != 16
            or set(byok.CANDIDATE_SHA256) != byok.ENVELOPE
            or byok.ADDED & set(baseline) or not byok.MODIFIED <= set(baseline)):
        raise AssertionError("Phase 9 sealed B manifest mismatch")
    expected = dict(baseline)
    for path, pin in byok.CANDIDATE_SHA256.items():
        raw = _git("show", B_COMMIT + ":" + path)
        if byok._digest(path, raw) != pin:
            raise AssertionError("Phase 9 sealed B byte mismatch: " + path)
        if path == "nayeon/desktop_alpha/first_run_connection_owner.py":
            byok._no_effect_imports(path, raw)
        expected[path] = ("100644", prior._blob(raw))
    if sealed != expected:
        raise AssertionError("Phase 9 sealed B full tree mismatch")
    _raw_delta(_git(*RAW, byok.PARENT, B_COMMIT), baseline, sealed, byok.ADDED, byok.MODIFIED)
    return sealed


def verified_fixture_blob(git, commit, tree, path):
    """Read a historical fixture blob and bind it to the verified tree entry."""
    raw = git("show", commit + ":" + path)
    if tree.get(path) != ("100644", prior._blob(raw)):
        raise AssertionError("Immutable Phase 9 historical fixture blob changed: " + path)
    return raw


def _development_tree():
    baseline = _sealed_b_tree()
    parent = B_COMMIT
    development_paths = set()
    for commit, tree, added in DEVELOPMENT:
        if _commit(commit) != (tree, [parent]):
            raise AssertionError("Phase 9 development commit tree or parent mismatch")
        current = _tree(tree)
        if (set(current) != set(baseline) | added or added & set(baseline)
                or any(current.get(path) != ref for path, ref in baseline.items())
                or any(current[path][0] != "100644" for path in added)):
            raise AssertionError("Phase 9 development additions mismatch")
        _raw_delta(_git(*RAW, parent, commit), baseline, current, added, frozenset())
        development_paths.update(added)
        parent, baseline = commit, current
    if (parent != CHECKPOINT or len(development_paths) != 15
            or {p for p in development_paths if p.startswith("nayeon/")} != MEMORY_SOURCES):
        raise AssertionError("Phase 9 development manifest mismatch")
    return baseline


def _digest(path, raw):
    if path == SELF:
        matches = list(SELF_PIN.finditer(raw))
        if len(matches) != 1:
            raise AssertionError("Phase 9 requires a single self pin")
        start, end = matches[0].span(2)
        raw = raw[:start] + b"0" * 64 + raw[end:]
    return hashlib.sha256(raw).hexdigest()


def _disk_inventory(paths):
    """Reject extra directories and entries even when Git has no record of them."""
    expected = {}
    for path in paths:
        current = PurePosixPath(path)
        expected[path] = False
        for parent in current.parents:
            if parent.parts:
                expected[parent.as_posix()] = True
    pending = [ROOT]
    found = set()
    metadata_found = False
    legacy._reject_linked_parents(ROOT / "phase9-source-check")
    try:
        while pending:
            for entry in pending.pop().iterdir():
                path = entry.relative_to(ROOT).as_posix()
                info = entry.lstat()
                if getattr(info, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(info.st_mode):
                    raise AssertionError("Phase 9 linked or reparse disk entry: " + path)
                directory = stat.S_ISDIR(info.st_mode)
                if path == ".git":
                    # A Git worktree has a regular pointer file here.
                    if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                        raise AssertionError("Phase 9 invalid checkout metadata entry")
                    metadata_found = True
                    continue
                if path not in expected or expected[path] != directory or path in found:
                    raise AssertionError("Phase 9 unexpected disk inventory: " + path)
                found.add(path)
                if directory:
                    pending.append(entry)
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise AssertionError("Phase 9 nonregular or hardlinked disk entry: " + path)
    except OSError:
        raise AssertionError("Unable to verify Phase 9 disk inventory") from None
    if not metadata_found or found != set(expected):
        raise AssertionError("Phase 9 incomplete disk inventory")


_INDEX_DEBUG = re.compile(
    rb"([^\0\n]+)\0  ctime: -?\d+:\d+\n  mtime: -?\d+:\d+\n"
    rb"  dev: \d+\tino: \d+\n  uid: \d+\tgid: \d+\n  size: \d+\tflags: 0\n"
)


def _index_flags(index):
    prior._index_flags(index)
    raw = _git("ls-files", "--debug", "--sparse", "-z")
    offset = 0
    found = set()
    for match in _INDEX_DEBUG.finditer(raw):
        path = match[1].decode("utf-8", "strict")
        if match.start() != offset or path in found:
            raise AssertionError("Unsupported Phase 9 index flags")
        found.add(path)
        offset = match.end()
    if offset != len(raw) or found != set(index):
        raise AssertionError("Unsupported Phase 9 index flags")


def assert_phase9_integrity():
    """Prove exact current development Git, index and raw checkout bytes."""
    if _git("branch", "--show-current") != (BRANCH + "\n").encode("ascii"):
        raise AssertionError("Wrong Phase 9 development branch")
    if Path(_git("rev-parse", "--show-toplevel").decode("utf-8").rstrip("\n")) != ROOT:
        raise AssertionError("Wrong Phase 9 Git checkout root")
    if (_git("rev-parse", "--show-object-format") != b"sha1\n"
            or _git("for-each-ref", "--format=%(refname)", "refs/replace") != b""):
        raise AssertionError("Unsupported Phase 9 Git object environment")
    head = byok._oid("rev-parse", "HEAD")
    for ancestor in (prior.PROTECTED, byok.PARENT, B_COMMIT):
        _git("merge-base", "--is-ancestor", ancestor, head)
    baseline = _development_tree()
    committed = baseline
    if head != CHECKPOINT:
        tree, parents = _commit(head)
        if parents != [CHECKPOINT]:
            raise AssertionError("Phase 9 expected the sole direct candidate child")
        committed = _tree(tree)
    if (len(ADDED) != 2 or len(MODIFIED) != 23 or len(ENVELOPE) != 25
            or set(CANDIDATE_SHA256) != ENVELOPE or ADDED & set(baseline)
            or any(baseline.get(path, ("",))[0] != "100644" for path in MODIFIED)
            or any(type(pin) is not str or not re.fullmatch(r"[0-9a-f]{64}", pin)
                   or pin == "0" * 64
                   for pin in CANDIDATE_SHA256.values())):
        raise AssertionError("Phase 9 unapproved or unfinalized candidate manifest")
    index = prior._index()
    _index_flags(index)
    untracked = prior._others("--exclude-standard")
    ignored = prior._others("--ignored", "--exclude-standard")
    prior._canonical_paths(set(committed) | set(index) | untracked | ignored | ENVELOPE)
    if ignored:
        raise AssertionError("Phase 9 ignored inventory")
    _disk_inventory(set(baseline) | ADDED)
    expected = dict(baseline)
    for path, pin in CANDIDATE_SHA256.items():
        raw = byok._disk(path)
        if (_digest(path, raw) != pin
                or (path == SELF and SELF_PIN.search(raw)[2] != pin.encode("ascii"))):
            raise AssertionError("Phase 9 candidate byte mismatch: " + path)
        if path == byok.SELF and not raw.startswith(_git("show", B_COMMIT + ":" + path)):
            raise AssertionError("Phase 9 sealed B source prefix mismatch")
        expected[path] = ("100644", prior._blob(raw))
        if expected[path] == baseline.get(path):
            raise AssertionError("Phase 9 missing candidate modification: " + path)
    for path, ref in baseline.items():
        if path in MODIFIED:
            continue
        if committed.get(path) != ref or index.get(path) != ref:
            raise AssertionError("Frozen BYOK A historical file modified")
        reader = byok._disk if path in byok.ENVELOPE else prior._frozen
        if prior._blob(reader(path)) != ref[1]:
            if path in byok.ENVELOPE:
                raise AssertionError("BYOK B candidate byte mismatch: " + path)
            raise AssertionError("Phase 9 frozen disk bytes modified: " + path)
    raw_work = _git(*RAW)
    raw_index = _git(*RAW, "--cached")
    if head == CHECKPOINT and index == baseline:
        if untracked != ADDED or raw_index:
            raise AssertionError("Phase 9 incomplete unstaged candidate")
        prior._raw_work(raw_work, index, changed=MODIFIED)
        return "COMPLETE_UNSTAGED"
    if index != expected or untracked:
        raise AssertionError("Phase 9 partial stage or extra inventory")
    prior._raw_work(raw_work, index, changed=set())
    if head == CHECKPOINT:
        _raw_delta(raw_index, baseline, expected, ADDED, MODIFIED)
        return "EXACT_STAGED"
    if committed != expected or raw_index:
        raise AssertionError("Phase 9 unapproved child inventory or index")
    _raw_delta(_git(*RAW, CHECKPOINT, head), baseline, expected, ADDED, MODIFIED)
    return "EXACT_CHILD"


def project_memory_sources(actual):
    if type(actual) is not set or any(type(path) is not str for path in actual):
        raise AssertionError("Untrusted Phase 9 inventory")
    if actual & MEMORY_SOURCES:
        state = assert_phase9_integrity()
        if type(state) is not str or state not in STATES:
            raise AssertionError("Unadmitted Phase 9 Memory projection")
    return actual - MEMORY_SOURCES


def assert_checkpoint_branch(testcase, branch):
    if branch == BRANCH:
        state = assert_phase9_integrity()
        testcase.assertTrue(type(state) is str and state in STATES)
    else:
        testcase.assertEqual(branch, PRODUCT_BRANCH)


def assert_live_head(testcase, state):
    branch = _git("branch", "--show-current")
    parent = CHECKPOINT if branch == (BRANCH + "\n").encode("ascii") else byok.PARENT
    head = byok._oid("rev-parse", "HEAD")
    if state == "EXACT_CHILD":
        testcase.assertEqual(_git("rev-list", "--parents", "-n", "1", head),
                             f"{head} {parent}\n".encode("ascii"))
    else:
        testcase.assertEqual(head, parent)


# Keep the exact 49fb verifier and projection available for explicit replay.
_assert_phase9_historical = assert_phase9_integrity
_project_historical_memory_sources = project_memory_sources
_assert_historical_live_head = assert_live_head


def assert_phase9_integrity():
    from tests.phase9_functional_scope_migration import assert_functional_integrity

    return assert_functional_integrity()


def project_memory_sources(actual):
    from tests.phase9_functional_scope_migration import MEMORY_SOURCES as approved

    if type(actual) is not set or any(type(path) is not str for path in actual):
        raise AssertionError("Untrusted Phase 9 inventory")
    if actual & approved:
        state = assert_phase9_integrity()
        if type(state) is not str or state not in STATES:
            raise AssertionError("Unadmitted Phase 9 Memory projection")
    return actual - approved


def assert_live_head(testcase, state):
    branch = _git("branch", "--show-current")
    if branch == (PRODUCT_BRANCH + "\n").encode("ascii"):
        return _assert_historical_live_head(testcase, state)
    if branch != (BRANCH + "\n").encode("ascii"):
        raise AssertionError("Wrong Phase 9 live checkout branch")

    from tests.phase9_functional_scope_migration import PARENT

    verified = assert_phase9_integrity()
    testcase.assertTrue(type(verified) is str and verified in STATES)
    testcase.assertEqual(verified, state)
    head = byok._oid("rev-parse", "HEAD")
    if state == "EXACT_CHILD":
        testcase.assertEqual(_git("rev-list", "--parents", "-n", "1", head),
                             f"{head} {PARENT}\n".encode("ascii"))
    else:
        testcase.assertEqual(head, PARENT)


# The current development route now has the authenticated closed-gate parent.
_assert_functional_live_head = assert_live_head


def assert_live_head(testcase, state):
    branch = _git("branch", "--show-current")
    if branch != (BRANCH + "\n").encode("ascii"):
        return _assert_functional_live_head(testcase, state)

    from tests.phase9_functional_scope_migration import ACTIVATION_BASE

    verified = assert_phase9_integrity()
    testcase.assertTrue(type(verified) is str and verified in STATES)
    testcase.assertEqual(verified, state)
    head = byok._oid("rev-parse", "HEAD")
    if state == "EXACT_CHILD":
        testcase.assertEqual(_git("rev-list", "--parents", "-n", "1", head),
                             f"{head} {ACTIVATION_BASE}\n".encode("ascii"))
    else:
        testcase.assertEqual(head, ACTIVATION_BASE)


_assert_activation_live_head = assert_live_head


def assert_live_head(testcase, state):
    if _git("branch", "--show-current") != (BRANCH + "\n").encode("ascii"):
        return _assert_activation_live_head(testcase, state)

    from tests.phase9_conversation_scope_migration import PARENT

    verified = assert_phase9_integrity()
    testcase.assertTrue(type(verified) is str and verified in STATES)
    testcase.assertEqual(verified, state)
    head = byok._oid("rev-parse", "HEAD")
    if state == "EXACT_CHILD":
        testcase.assertEqual(_git("rev-list", "--parents", "-n", "1", head),
                             f"{head} {PARENT}\n".encode("ascii"))
    else:
        testcase.assertEqual(head, PARENT)


def project_memory_sources(actual):
    from tests.phase9_conversation_scope_migration import MEMORY_SOURCES as added
    from tests.phase9_functional_scope_migration import MEMORY_SOURCES as previous

    if type(actual) is not set or any(type(path) is not str for path in actual):
        raise AssertionError("Untrusted Phase 9 inventory")
    approved = added | previous
    if actual & approved:
        state = assert_phase9_integrity()
        if type(state) is not str or state not in STATES:
            raise AssertionError("Unadmitted Phase 9 Memory projection")
    return actual - approved
