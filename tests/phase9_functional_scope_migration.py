"""Read-only qualification guard for the exact closed-gate Phase 9 batch."""
import hashlib
import os
from pathlib import Path
import re

from tests import phase9_memory_scope_migration as memory


PARENT = "d0e52d1dbc9fafb32587072fd14ac3aa04eefeb6"
PARENT_TREE = "3583cfa9e56c2ebe05dfb576565d61fb12c9628b"
PROTECTED_ANCESTORS = (memory.prior.PROTECTED, memory.byok.PARENT, memory.B_COMMIT)
SELF = "tests/phase9_functional_scope_migration.py"
SELF_PIN = re.compile(
    rb'^    ("tests/phase9_functional_scope_migration.py": ")([0-9a-f]{64})(",)$',
    re.MULTILINE,
)
FUNCTIONAL_SHA256 = {
    "nayeon/desktop_alpha/application.py": "1e4ee06cfe230b39ad4b160c4e5a0ed6041137a9ea97d5e5f32a7a5fdff2ba48",
    "nayeon/desktop_alpha/workspace_window.py": "8eedeeb5ec2b16e9d409b7d8bbf4a140159c8589cf9fa09af8954854c08d9f0b",
    "nayeon/desktop_alpha/memory_application_composition.py": "76e991606c8f526c59758d65d15c8fcdb33157a6299c15cc91dcf537e14bb8c3",
    "nayeon/desktop_alpha/memory_management_window.py": "0003d5ce567792d5ddd02c1c439715fff8fc1ec7d7b8244bb081e2d27e6403ad",
    "nayeon/desktop_alpha/memory_local_admission.py": "28ab2bee98a3dd34d59f3c627442985bfa0602c00128d86324e98e93eae9b880",
    "nayeon/desktop_alpha/memory_save_window.py": "053fc32057f6fd692a401e7ca51dfee37fc25fc0b718b36a789d24ca76cf1deb",
    "nayeon/memory/management_owner.py": "7308be2abf689f640390451d6d2a749d039adb34339d4e102d6993d4a3b19671",
    "nayeon/memory/mutation_journal.py": "7eac1ebaf32bdb5c501deb4dc8ba2b8fc827110925104996ffcdfa88ee1cb8f7",
    "nayeon/memory/windows_journal_protection.py": "c2f77760774c7a1617f87fe6516da1dea11dd8b24e2b22bf079dd3fcc0ba44b8",
    "nayeon/memory/windows_memory_transaction.py": "753d0d1ec0815f85ea84fc041e9c096cc8c8f10117a66dad08397f3b893258fd",
    "nayeon/memory/windows_mutation_journal.py": "96cfe663565c8727808fdbcf06a2ee5ba0125de4ef8e34c09a692b5fd7ae0151",
    "nayeon/memory/windows_owner_identity.py": "3f41adeac1ec1dd0012e5421849f9e57d4a92ad3744972e3c208feaa32a7d8f6",
    "nayeon/memory/windows_snapshot_protection.py": "2da7cb3e2a3f10990f6e2b8856374cbe212244cc3bed295890a97a54c65af309",
    "nayeon/memory/windows_snapshot_store.py": "564b46c02b0e2035d9fc462507a787ea5240f91d5fa5eda4085a883e1ef6801f",
    "tests/test_personal_memory_application.py": "c5a621588362c50df620e7b92a37f1bfdc5c54d508beae698a84167d7e5db219",
    "tests/test_personal_memory_management_owner.py": "9aeaa7178d8b8cbffcace63d9b7ee045e6346aecf420c155832f7a7c71637351",
    "tests/test_personal_memory_management_tk.py": "2b640a2de79a561dcbf402f250316ba1d8ee374142bf8b0dc9049d5969c3babf",
    "tests/test_personal_memory_local_admission.py": "5468d0e9a3efce11cacac6764e0f4117de5ce9eb5e683546d0ff6a9bc154134f",
    "tests/test_personal_memory_mutation_journal.py": "602b6632adedce8945f381fb0795f475f52f3bfc79441d17945e99a5eee608dd",
    "tests/test_personal_memory_save_tk.py": "c79bebfa09b21909b8b9884042ab7f697f3434a1ea14808350636b7b2535b0a1",
    "tests/test_personal_memory_windows_journal_protection.py": "1b2b4463da31b7e801ea1ec00b264548dfb6b3098c4b39acbfd51884ec851b75",
    "tests/test_personal_memory_windows_mutation_journal.py": "c866d4d05e0b4c57b9bb539f249451a0ba13f9067f954fe8b81a1d3d7b914ea7",
    "tests/test_personal_memory_windows_owner_identity.py": "0597eda8aeffc9a2a333df8cb1e8e513e80ada319d37c92a3739e5704fdf8782",
    "tests/test_personal_memory_windows_snapshot_protection.py": "eff9d0d1701cc02f8feb7f13ebb3f0c9b32421faf27918839493b280c8398e8e",
    "tests/test_personal_memory_windows_snapshot_store.py": "662d64bb53a85f0ab42b056b625f93feeabb41c7fc376c9a423ed09fbc68c00e",
    "tests/test_personal_memory_windows_transaction.py": "be3b4570bf6659d592f59b6f1b0d25f2245ac864ac8482366cff9d02413ad1fc",
}
TEST_SHA256 = {
    "tests/phase9_memory_scope_migration.py": "ce0cd5d984822f606e6918f8b94f052346ca971e2ea64fc37f19bf30da672e8f",
    "tests/test_presentation_configuration_view.py": "f5726c1a6c1ace5872f62a933f35e9ce5073dc76a4a923cced7d886cedee663f",
    "tests/test_phase9_memory_scope_integrity.py": "39de59f10260f6a6670cdc3b4d0c807a50c790b09690f260b489851d0683c6da",
    "tests/phase9_functional_scope_migration.py": "ad94d2c456137e0e995cd4285e81446b354bb3e3220909733505675455b21b81",
    "tests/test_phase9_functional_scope_integrity.py": "13cb61da7e8d193f003d2bcbdf4e463c9b0811a628ed80911bf7b725ecb33e28",
}
FUNCTIONAL_MODIFIED = frozenset({
    "nayeon/desktop_alpha/application.py",
    "nayeon/desktop_alpha/workspace_window.py",
})
FUNCTIONAL_ADDED = frozenset(FUNCTIONAL_SHA256) - FUNCTIONAL_MODIFIED
TEST_ADDED = frozenset({SELF, "tests/test_phase9_functional_scope_integrity.py"})
TEST_MODIFIED = frozenset({
    memory.SELF,
    "tests/test_phase9_memory_scope_integrity.py",
    "tests/test_presentation_configuration_view.py",
})
ADDED = FUNCTIONAL_ADDED | TEST_ADDED
MODIFIED = FUNCTIONAL_MODIFIED | TEST_MODIFIED
MEMORY_SOURCES = memory.MEMORY_SOURCES | frozenset(
    path for path in FUNCTIONAL_ADDED if path.startswith("nayeon/"))


def _check_pin(path, raw, pin):
    if path == SELF:
        matches = list(SELF_PIN.finditer(raw))
        if len(matches) != 1 or matches[0][2] != pin.encode("ascii"):
            raise AssertionError("Phase 9 functional self pin literal mismatch")
        start, end = matches[0].span(2)
        raw = raw[:start] + b"0" * 64 + raw[end:]
    if hashlib.sha256(raw).hexdigest() != pin:
        raise AssertionError("Phase 9 functional candidate byte mismatch: " + path)


def _parent_tree():
    """Prove the original 49fb envelope as the immutable d0e52 child."""
    git = memory._git
    if memory._commit(PARENT) != (PARENT_TREE, [memory.CHECKPOINT]):
        raise AssertionError("Phase 9 integrity predecessor tree or parent mismatch")
    baseline = memory._development_tree()
    parent = memory._tree(PARENT_TREE)
    if (len(memory.ADDED) != 2 or len(memory.MODIFIED) != 23
            or set(memory.CANDIDATE_SHA256) != memory.ENVELOPE
            or memory.ADDED & baseline.keys()
            or any(baseline.get(path, ("",))[0] != "100644" for path in memory.MODIFIED)):
        raise AssertionError("Phase 9 integrity predecessor manifest mismatch")
    expected = dict(baseline)
    for path, pin in memory.CANDIDATE_SHA256.items():
        raw = memory.verified_fixture_blob(git, PARENT, parent, path)
        if (memory._digest(path, raw) != pin
                or (path == memory.SELF and memory.SELF_PIN.search(raw)[2] != pin.encode("ascii"))):
            raise AssertionError("Phase 9 integrity predecessor byte mismatch: " + path)
        if path == memory.byok.SELF:
            sealed = memory.verified_fixture_blob(
                git, memory.B_COMMIT, memory._tree(memory.B_TREE), path)
            if not raw.startswith(sealed):
                raise AssertionError("Phase 9 sealed B source prefix mismatch")
        expected[path] = ("100644", memory.prior._blob(raw))
        if baseline.get(path) == expected[path]:
            raise AssertionError("Phase 9 integrity predecessor missing change: " + path)
    if parent != expected:
        raise AssertionError("Phase 9 integrity predecessor full tree mismatch")
    memory._raw_delta(git(*memory.RAW, memory.CHECKPOINT, PARENT),
                      baseline, parent, memory.ADDED, memory.MODIFIED)
    return parent


def _checkout_head():
    git = memory._git
    repo_overrides = {
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SHALLOW_FILE",
        "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE",
    }
    if repo_overrides.intersection(os.environ):
        raise AssertionError("Unsupported Phase 9 functional Git environment override")
    if git("branch", "--show-current") != (memory.BRANCH + "\n").encode("ascii"):
        raise AssertionError("Wrong Phase 9 functional development branch")
    root = Path(git("rev-parse", "--show-toplevel").decode("utf-8").rstrip("\n"))
    if root.as_posix() != memory.ROOT.as_posix():
        raise AssertionError("Wrong Phase 9 functional Git checkout root")
    if (git("rev-parse", "--show-object-format") != b"sha1\n"
            or git("rev-parse", "--is-shallow-repository") != b"false\n"
            or git("for-each-ref", "--format=%(refname)", "refs/replace") != b""):
        raise AssertionError("Unsupported Phase 9 functional Git object environment")
    head = memory.byok._oid("rev-parse", "HEAD")
    ref = "refs/heads/" + memory.BRANCH
    if (git("symbolic-ref", "--quiet", "HEAD") != (ref + "\n").encode("ascii")
            or memory.byok._oid("show-ref", "--verify", "--hash", "--", ref) != head):
        raise AssertionError("Phase 9 functional branch ref and HEAD mismatch")
    return head


def assert_functional_integrity():
    """Prove one complete checkout of the literal 31-file qualification envelope."""
    git, prior = memory._git, memory.prior
    head = _checkout_head()
    baseline = _parent_tree()
    if head == PARENT:
        committed = baseline
    else:
        tree, parents = memory._commit(head)
        if parents != [PARENT]:
            raise AssertionError("Phase 9 functional expected a sole direct child")
        committed = memory._tree(tree)
    # Keep Git's live ancestry walk as well as the authenticated single-parent chain.
    for ancestor in PROTECTED_ANCESTORS:
        if git("merge-base", "--is-ancestor", ancestor, head) != b"":
            raise AssertionError("Unexpected Phase 9 functional ancestry output: " + ancestor)
    pins = {**FUNCTIONAL_SHA256, **TEST_SHA256}
    if (len(FUNCTIONAL_SHA256) != 26 or len(FUNCTIONAL_ADDED) != 24
            or TEST_SHA256.keys() != TEST_ADDED | TEST_MODIFIED
            or set(pins) != ADDED | MODIFIED or len(pins) != 31
            or ADDED & baseline.keys()
            or any(baseline.get(path, ("",))[0] != "100644" for path in MODIFIED)
            or any(type(pin) is not str or not re.fullmatch(r"[0-9a-f]{64}", pin)
                   or pin == "0" * 64 for pin in pins.values())):
        raise AssertionError("Phase 9 functional unapproved or unfinalized manifest")
    index = prior._index()
    memory._index_flags(index)
    untracked = prior._others("--exclude-standard")
    ignored = prior._others("--ignored", "--exclude-standard")
    prior._canonical_paths(committed.keys() | index.keys() | untracked | ignored | pins.keys())
    if ignored:
        raise AssertionError("Phase 9 functional ignored inventory")
    memory._disk_inventory(baseline.keys() | ADDED)

    original = memory.verified_fixture_blob(git, PARENT, baseline, memory.SELF)
    expected = dict(baseline)
    staged_bytes = {}
    for path, pin in pins.items():
        raw = memory.byok._disk(path)
        _check_pin(path, raw, pin)
        if path == memory.SELF and not raw.startswith(original):
            raise AssertionError("Phase 9 integrity predecessor source prefix mismatch")
        expected[path] = ("100644", prior._blob(raw))
        if expected[path] == baseline.get(path):
            raise AssertionError("Phase 9 functional missing modification: " + path)
        staged_bytes[path] = raw
    for path, ref in baseline.items():
        if path in MODIFIED:
            continue
        if committed.get(path) != ref or index.get(path) != ref:
            error = AssertionError("Phase 9 functional frozen commit or index changed: " + path)
            if path == "nayeon/desktop_alpha/window.py" and committed.get(path) == ref:
                # The sealed 8.37 wrapper translates this exact BYOK refusal.
                # Keep the Phase 9 reason as its cause for the live index canary.
                raise AssertionError("Frozen BYOK A historical file modified") from error
            raise error
        byok_path = path in memory.byok.ENVELOPE
        reader = memory.byok._disk if byok_path else prior._frozen
        if prior._blob(reader(path)) != ref[1]:
            reason = ("BYOK B candidate byte mismatch: " if byok_path
                      else "Phase 9 frozen disk bytes modified: ")
            raise AssertionError(reason + path)

    raw_work = git(*memory.RAW)
    raw_index = git(*memory.RAW, "--cached")
    if head == PARENT and index == baseline:
        if untracked != ADDED or raw_index:
            raise AssertionError("Phase 9 functional incomplete unstaged candidate")
        prior._raw_work(raw_work, index, changed=MODIFIED)
        return "COMPLETE_UNSTAGED"
    if index != expected or untracked:
        raise AssertionError("Phase 9 functional partial stage or extra inventory")
    prior._raw_work(raw_work, index, changed=set())
    if head == PARENT:
        memory._raw_delta(raw_index, baseline, expected, ADDED, MODIFIED)
        state = "EXACT_STAGED"
    else:
        if committed != expected or raw_index:
            raise AssertionError("Phase 9 functional unapproved child inventory or index")
        memory._raw_delta(git(*memory.RAW, PARENT, head), baseline, expected, ADDED, MODIFIED)
        state = "EXACT_CHILD"
    for path, raw in staged_bytes.items():
        if git("cat-file", "blob", index[path][1]) != raw:
            raise AssertionError("Phase 9 functional Git blob byte mismatch: " + path)
    return state


# Keep the closed-gate verifier callable for authenticated historical replay.
_assert_functional_historical = assert_functional_integrity

ACTIVATION_BASE = "2f04cf16385e8bbe0ab15c840791c033be78b8cd"
ACTIVATION_BASE_TREE = "ab49f6d5b902b261a95cb4a86e01ba591db9663c"
ACTIVATION_SOURCE = "nayeon/desktop_alpha/memory_application_composition.py"
ACTIVATION_MODIFIED = frozenset({
    ACTIVATION_SOURCE,
    "tests/test_personal_memory_application.py",
    SELF,
    memory.SELF,
    "tests/test_phase9_functional_scope_integrity.py",
    "tests/test_presentation_configuration_view.py",
})
ACTIVATION_SELF_SHA256 = "d0c74fad5777e16e308dfe9744f582b50f7fdd6476d7cfda8b57771cf72cdffa"
_ACTIVATION_SELF_PIN = re.compile(rb'^ACTIVATION_SELF_SHA256 = "([0-9a-f]{64})"$', re.MULTILINE)
ACTIVATION_SHA256 = {
    ACTIVATION_SOURCE: "5d21793672fbc0e2707a6db65f19487bcf8795f1879ba3705d266985a354e2a5",
    "tests/test_personal_memory_application.py": "c2ccda6516669be1ce2299cd218568b28b31e8642228beb87e4dc8ca22fa1d1d",
    SELF: ACTIVATION_SELF_SHA256,
    memory.SELF: "2270fe91560391ee6d3819704b90478e52fda17210e9255d09c4384982fb3d47",
    "tests/test_phase9_functional_scope_integrity.py": "30a60dd3e8782a3e91d2bdfaec64254e1a9472f3cf93594459794159e6a80a8b",
    "tests/test_presentation_configuration_view.py": "f77c4962704e9f43fa73b8f35449570e2d1f9b164267deb508d04ad20f8abc95",
}


def _check_activation_pin(path, raw):
    pin = ACTIVATION_SHA256[path]
    if path == SELF:
        matches = list(_ACTIVATION_SELF_PIN.finditer(raw))
        if len(matches) != 1 or matches[0][1] != pin.encode("ascii"):
            raise AssertionError("Phase 9 activation self pin literal mismatch")
        start, end = matches[0].span(1)
        raw = raw[:start] + b"0" * 64 + raw[end:]
    if hashlib.sha256(raw).hexdigest() != pin:
        raise AssertionError("Phase 9 activation candidate byte mismatch: " + path)


def check_live_source_pin(path, raw):
    if path == ACTIVATION_SOURCE:
        _check_activation_pin(path, raw)
    else:
        _check_pin(path, raw, FUNCTIONAL_SHA256[path])


def _activation_baseline():
    if memory._commit(ACTIVATION_BASE) != (ACTIVATION_BASE_TREE, [PARENT]):
        raise AssertionError("Phase 9 closed-gate commit tree or parent mismatch")
    parent = _parent_tree()
    baseline = memory._tree(ACTIVATION_BASE_TREE)
    changed = {path for path in parent if parent[path] != baseline.get(path)}
    if (baseline.keys() != parent.keys() | ADDED or changed != MODIFIED
            or any(baseline[path][0] != "100644" for path in ADDED | MODIFIED)):
        raise AssertionError("Phase 9 closed-gate baseline manifest mismatch")
    memory._raw_delta(memory._git(*memory.RAW, PARENT, ACTIVATION_BASE), parent, baseline,
                      ADDED, MODIFIED)
    return baseline


def assert_functional_integrity():
    """Prove the exact controlled candidate in one of the three review topologies."""
    git, prior = memory._git, memory.prior
    head = _checkout_head()
    baseline = _activation_baseline()
    committed = baseline
    if head != ACTIVATION_BASE:
        tree, parents = memory._commit(head)
        if parents != [ACTIVATION_BASE]:
            raise AssertionError("Phase 9 activation expected a sole direct child")
        committed = memory._tree(tree)
    for ancestor in (*PROTECTED_ANCESTORS, ACTIVATION_BASE):
        if git("merge-base", "--is-ancestor", ancestor, head) != b"":
            raise AssertionError("Unexpected Phase 9 activation ancestry output: " + ancestor)
    if (ACTIVATION_SHA256.keys() != ACTIVATION_MODIFIED or len(ACTIVATION_MODIFIED) != 6
            or any(baseline.get(path, ("",))[0] != "100644" for path in ACTIVATION_MODIFIED)
            or any(type(pin) is not str or not re.fullmatch(r"[0-9a-f]{64}", pin) or pin == "0" * 64
                   for pin in ACTIVATION_SHA256.values())):
        raise AssertionError("Phase 9 activation unapproved or unfinalized manifest")

    index = prior._index()
    memory._index_flags(index)
    untracked = prior._others("--exclude-standard")
    ignored = prior._others("--ignored", "--exclude-standard")
    prior._canonical_paths(committed.keys() | index.keys() | untracked | ignored | baseline.keys())
    if ignored or untracked:
        raise AssertionError("Phase 9 activation unexpected Git inventory")
    memory._disk_inventory(baseline)

    expected = dict(baseline)
    staged_bytes = {}
    for path in sorted(ACTIVATION_MODIFIED):
        raw = memory.byok._disk(path)
        _check_activation_pin(path, raw)
        if path in {SELF, memory.SELF}:
            preimage = memory.verified_fixture_blob(git, ACTIVATION_BASE, baseline, path)
            _check_pin(path, preimage, TEST_SHA256[path])
            if not raw.startswith(preimage):
                raise AssertionError("Phase 9 activation verifier prefix mismatch: " + path)
        expected[path] = ("100644", prior._blob(raw))
        if expected[path] == baseline[path]:
            raise AssertionError("Phase 9 activation missing modification: " + path)
        staged_bytes[path] = raw

    closed_gate_pins = {**FUNCTIONAL_SHA256, **TEST_SHA256}
    for path, entry in baseline.items():
        if path in ACTIVATION_MODIFIED:
            continue
        if committed.get(path) != entry or index.get(path) != entry:
            error = AssertionError("Phase 9 functional frozen commit or index changed: " + path)
            if path == "nayeon/desktop_alpha/window.py" and committed.get(path) == entry:
                raise AssertionError("Frozen BYOK A historical file modified") from error
            raise error
        if path in closed_gate_pins:
            raw = memory.byok._disk(path)
            _check_pin(path, raw, closed_gate_pins[path])
        elif path in memory.byok.ENVELOPE:
            raw = memory.byok._disk(path)
            if prior._blob(raw) != entry[1]:
                raise AssertionError("BYOK B candidate byte mismatch: " + path)
        else:
            raw = prior._frozen(path)
        if prior._blob(raw) != entry[1]:
            raise AssertionError("Phase 9 frozen disk bytes modified: " + path)

    raw_work = git(*memory.RAW)
    raw_index = git(*memory.RAW, "--cached")
    if head == ACTIVATION_BASE and index == baseline:
        if raw_index:
            raise AssertionError("Phase 9 activation inconsistent unstaged index")
        prior._raw_work(raw_work, index, changed=ACTIVATION_MODIFIED)
        return "COMPLETE_UNSTAGED"
    if index != expected:
        raise AssertionError("Phase 9 activation partial stage or extra inventory")
    prior._raw_work(raw_work, index, changed=set())
    if head == ACTIVATION_BASE:
        memory._raw_delta(raw_index, baseline, expected, frozenset(), ACTIVATION_MODIFIED)
        state = "EXACT_STAGED"
    else:
        if committed != expected or raw_index:
            raise AssertionError("Phase 9 activation unapproved child inventory or index")
        memory._raw_delta(git(*memory.RAW, ACTIVATION_BASE, head), baseline, expected,
                          frozenset(), ACTIVATION_MODIFIED)
        state = "EXACT_CHILD"
    for path, raw in staged_bytes.items():
        if git("cat-file", "blob", index[path][1]) != raw:
            raise AssertionError("Phase 9 activation Git blob byte mismatch: " + path)
    return state


_assert_activation_historical = assert_functional_integrity


def assert_functional_integrity():
    from tests.phase9_conversation_scope_migration import assert_conversation_integrity

    return assert_conversation_integrity()
