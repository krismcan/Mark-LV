"""Exact successor of the published Phase 9 revocation checkpoint."""
import hashlib
import re

from tests import phase9_functional_scope_migration as functional
from tests import phase9_memory_scope_migration as memory


PARENT = "72fc168f9eb415de4883fb95b06f67b25439699a"
PARENT_TREE = "6e560af7ea9b831db7513e0be0257850e585c392"
SELF = "tests/phase9_conversation_scope_migration.py"
ADDED = frozenset({
    "docs/phase_9_personal_conversation_memory_review.md",
    "nayeon/desktop_alpha/conversation_memory.py",
    "nayeon/memory/conversation_context.py",
    SELF,
    "tests/test_personal_memory_conversation.py",
    "tests/test_phase9_conversation_scope_integrity.py",
})
MODIFIED = frozenset({
    "nayeon/desktop_alpha/application.py",
    "nayeon/desktop_alpha/conversation_session.py",
    "nayeon/desktop_alpha/memory_local_admission.py",
    functional.SELF,
    memory.SELF,
    "tests/test_phase9_functional_scope_integrity.py",
    "tests/test_phase9_memory_scope_integrity.py",
})
MEMORY_SOURCES = frozenset(path for path in ADDED if path.startswith("nayeon/"))
SELF_SHA256 = "1472940c5544119f258b37095e34ce430616e11709baa5ccc4e4733affd4fd37"
_SELF_PIN = re.compile(rb'^SELF_SHA256 = "([0-9a-f]{64})"$', re.MULTILINE)
SHA256 = {
    "docs/phase_9_personal_conversation_memory_review.md": "dd783ef07bac9491472d588a780e4e4a97e8953bf34fa54278ca506b638a0291",
    "nayeon/desktop_alpha/application.py": "fa121866a1a7aecb18d98613a09111bfd47ce6e78ccf6c1e957df40d76076046",
    "nayeon/desktop_alpha/conversation_memory.py": "ef49c339ee9c2a2f6c7a6208410de725d15e03e00d49c7f5dfbe08ed96338f31",
    "nayeon/desktop_alpha/conversation_session.py": "4771f78156642261a4a0dcf66ead50652f4ecd9f0e08661d9129258a4b111ae1",
    "nayeon/desktop_alpha/memory_local_admission.py": "5d62911fe38ed3b0cc7dafab9658eb2f89829f6213d6c1ca75e59983d074c81d",
    "nayeon/memory/conversation_context.py": "785b4ed85196d468121acd0724790a5ea102f879ce67001687b3487643ca8b01",
    SELF: SELF_SHA256,
    "tests/phase9_functional_scope_migration.py": "94fdf81ae63193bd19f9b7cb400e73e381d3033add0f3845524070f44ff05038",
    "tests/phase9_memory_scope_migration.py": "399ed97841b6e6573f67036c7de4ef14367cea226c795ec6489fb1e123715696",
    "tests/test_personal_memory_conversation.py": "95a7f62d2def187519dceffdc086aa344c48080047b627db0d3f612fc5aa15fa",
    "tests/test_phase9_conversation_scope_integrity.py": "0c688893bf7ea45c925d15b0da29c24abb65d1ed9ed61cdaaf0736dffed3fbba",
    "tests/test_phase9_functional_scope_integrity.py": "78e67d20d1d2bd073413fd0bc577c2211f8d5866a126fa5da9f12df195f9b3d7",
    "tests/test_phase9_memory_scope_integrity.py": "6538a7c96cf52c25895f8a9ddd718374714fd1ab83746e11a44e82752bab5450",
}


def _check_pin(path, raw):
    pin = SHA256[path]
    if path == SELF:
        matches = list(_SELF_PIN.finditer(raw))
        if len(matches) != 1 or matches[0][1] != pin.encode("ascii"):
            raise AssertionError("Phase 9 Conversation self pin literal mismatch")
        start, end = matches[0].span(1)
        raw = raw[:start] + b"0" * 64 + raw[end:]
    if hashlib.sha256(raw).hexdigest() != pin:
        raise AssertionError("Phase 9 Conversation candidate byte mismatch: " + path)


def _published_tree():
    git = memory._git
    ancestor = functional.ACTIVATION_BASE
    if memory._commit(PARENT) != (PARENT_TREE, [ancestor]):
        raise AssertionError("Phase 9 Conversation published tree or parent mismatch")
    closed_gate = functional._activation_baseline()
    for path, pin in {**functional.FUNCTIONAL_SHA256, **functional.TEST_SHA256}.items():
        raw = memory.verified_fixture_blob(git, ancestor, closed_gate, path)
        functional._check_pin(path, raw, pin)
    published = memory._tree(PARENT_TREE)
    expected = dict(closed_gate)
    for path in functional.ACTIVATION_MODIFIED:
        raw = memory.verified_fixture_blob(git, PARENT, published, path)
        functional._check_activation_pin(path, raw)
        if path in {functional.SELF, memory.SELF} and not raw.startswith(
                memory.verified_fixture_blob(git, ancestor, closed_gate, path)):
            raise AssertionError("Phase 9 published verifier prefix mismatch: " + path)
        expected[path] = ("100644", memory.prior._blob(raw))
        if expected[path] == closed_gate[path]:
            raise AssertionError("Phase 9 published revocation change missing: " + path)
    if published != expected:
        raise AssertionError("Phase 9 published revocation tree inventory mismatch")
    memory._raw_delta(git(*memory.RAW, ancestor, PARENT), closed_gate, published,
                      frozenset(), functional.ACTIVATION_MODIFIED)
    return published


def assert_conversation_integrity():
    git, prior = memory._git, memory.prior
    head = functional._checkout_head()
    baseline = _published_tree()
    committed = baseline
    if head != PARENT:
        tree, parents = memory._commit(head)
        if parents != [PARENT]:
            raise AssertionError("Phase 9 Conversation expected a sole direct child")
        committed = memory._tree(tree)
    for ancestor in (*functional.PROTECTED_ANCESTORS, functional.ACTIVATION_BASE, PARENT):
        if git("merge-base", "--is-ancestor", ancestor, head) != b"":
            raise AssertionError("Unexpected Phase 9 Conversation ancestry output: " + ancestor)
    if (len(ADDED) != 6 or len(MODIFIED) != 7 or ADDED & MODIFIED
            or SHA256.keys() != ADDED | MODIFIED or ADDED & baseline.keys()
            or any(baseline.get(path, ("",))[0] != "100644" for path in MODIFIED)
            or any(type(pin) is not str or not re.fullmatch(r"[0-9a-f]{64}", pin)
                   or pin == "0" * 64 for pin in SHA256.values())):
        raise AssertionError("Phase 9 Conversation unapproved or unfinalized manifest")

    index = prior._index()
    memory._index_flags(index)
    untracked = prior._others("--exclude-standard")
    ignored = prior._others("--ignored", "--exclude-standard")
    prior._canonical_paths(committed.keys() | index.keys() | untracked | ignored
                           | baseline.keys() | ADDED)
    if ignored or untracked - ADDED:
        raise AssertionError("Phase 9 Conversation unexpected Git inventory")
    memory._disk_inventory(baseline.keys() | ADDED)

    expected = dict(baseline)
    candidate = {}
    for path in sorted(ADDED | MODIFIED):
        raw = memory.byok._disk(path)
        _check_pin(path, raw)
        if path in {functional.SELF, memory.SELF} and not raw.startswith(
                memory.verified_fixture_blob(git, PARENT, baseline, path)):
            raise AssertionError("Phase 9 Conversation verifier prefix mismatch: " + path)
        expected[path] = ("100644", prior._blob(raw))
        if expected[path] == baseline.get(path):
            raise AssertionError("Phase 9 Conversation missing modification: " + path)
        candidate[path] = raw

    prior_pinned = (functional.FUNCTIONAL_SHA256.keys() | functional.TEST_SHA256.keys()
                    | functional.ACTIVATION_MODIFIED | memory.byok.ENVELOPE)
    for path, entry in baseline.items():
        if path in MODIFIED:
            continue
        if committed.get(path) != entry or index.get(path) != entry:
            # Older wrappers require the original refusal and cause chain.
            error = AssertionError("Phase 9 functional frozen commit or index changed: " + path)
            if path == "nayeon/desktop_alpha/window.py" and committed.get(path) == entry:
                raise AssertionError("Frozen BYOK A historical file modified") from error
            raise error
        reader = memory.byok._disk if path in prior_pinned else prior._frozen
        if prior._blob(reader(path)) != entry[1]:
            raise AssertionError("Phase 9 Conversation frozen disk bytes modified: " + path)

    work = git(*memory.RAW)
    staged = git(*memory.RAW, "--cached")
    if head == PARENT and index == baseline:
        if staged or untracked != ADDED:
            raise AssertionError("Phase 9 Conversation incomplete unstaged candidate")
        prior._raw_work(work, index, changed=MODIFIED)
        return "COMPLETE_UNSTAGED"
    if index != expected or untracked:
        raise AssertionError("Phase 9 Conversation partial stage or extra inventory")
    prior._raw_work(work, index, changed=set())
    if head == PARENT:
        memory._raw_delta(staged, baseline, expected, ADDED, MODIFIED)
        state = "EXACT_STAGED"
    else:
        if staged or committed != expected:
            raise AssertionError("Phase 9 Conversation unapproved child inventory or index")
        memory._raw_delta(git(*memory.RAW, PARENT, head), baseline, expected, ADDED, MODIFIED)
        state = "EXACT_CHILD"
    for path, raw in candidate.items():
        if git("cat-file", "blob", index[path][1]) != raw:
            raise AssertionError("Phase 9 Conversation Git blob byte mismatch: " + path)
    return state
