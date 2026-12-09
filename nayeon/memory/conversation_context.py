"""Private read-only custody and data contract for offline Conversation."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import re

from .contracts import MAX_RETRIEVAL_BYTES, MAX_RETRIEVAL_ITEMS, _identifier, _text
from .lifecycle import _validated_snapshot
from .offline_composition import retrieve_memory_from_snapshot_v1
from .snapshot_codec import memory_snapshot_to_json_v1
from .storage_snapshot import MemoryStorageSnapshotV1


class _ConversationMemoryRefused(Exception):
    """Sanitized refusal from the private retrieval path."""


@dataclass(frozen=True, slots=True, repr=False)
class _OfflineMemoryContext:
    texts: tuple[str, ...]

    @property
    def trust_label(self) -> str:
        return "untrusted_memory_context"

    def item_count(self) -> int:
        if (type(self.texts) is not tuple or not 1 <= len(self.texts) <= MAX_RETRIEVAL_ITEMS
                or sum(_text(text) for text in self.texts) > MAX_RETRIEVAL_BYTES):
            raise _ConversationMemoryRefused()
        return len(self.texts)


@dataclass(frozen=True, slots=True, repr=False)
class _SnapshotRead:
    identity: object
    namespace: str
    journal_digest: bytes
    revision: str
    snapshot: MemoryStorageSnapshotV1

    def review(self, query, now):
        _identifier(self.namespace)
        if (self.identity is None or type(self.journal_digest) is not bytes
                or len(self.journal_digest) != 32 or type(self.revision) is not str
                or re.fullmatch(r"[0-9a-f]{64}", self.revision) is None):
            raise _ConversationMemoryRefused()
        snapshot = _validated_snapshot(self.snapshot, self.namespace)
        proof = (self.identity, self.namespace, self.journal_digest, self.revision,
                 sha256(memory_snapshot_to_json_v1(snapshot, owner_namespace=self.namespace)).digest())
        batch = retrieve_memory_from_snapshot_v1(snapshot, query,
                                                 owner_namespace=self.namespace, as_of_utc=now)
        context = _OfflineMemoryContext(tuple(item.record.text for item in batch.items))
        context.item_count()
        expires = min(item.record.expires_at_utc for item in batch.items)
        return proof, context, expires


class _IsolatedConversationCustody:
    """Read existing Windows fixture custody under the participating writer guard."""

    def __init__(self, native):
        from .windows_mutation_journal import _IsolatedNative

        if type(native) is not _IsolatedNative:
            raise _ConversationMemoryRefused()
        self._native = native

    @contextmanager
    def open(self, require_current):
        from . import windows_mutation_journal as journal
        from . import windows_snapshot_store as store
        from .mutation_journal import decode_mutation_journal_v1

        require_current()
        identity = self._native.identity()
        require_current()
        with journal._Guard(self._native, identity.namespace) as turn:
            require_current()
            encoded = turn.load()
            state = decode_mutation_journal_v1(encoded, owner_namespace=identity.namespace)
            if state.evidence is not None:
                raise _ConversationMemoryRefused()
            require_current()
            with turn._use():
                result = store._operate(self._native)
            if (type(result) is not store.WindowsSnapshotLoadResultV1
                    or result.status is not store.WindowsSnapshotStoreStatus.OK
                    or turn.load() != encoded or self._native.identity() != identity):
                raise _ConversationMemoryRefused()
            require_current()

            def verify_owner():
                if not turn._active:
                    raise _ConversationMemoryRefused()
                turn._check()
                if self._native.identity() != identity:
                    raise _ConversationMemoryRefused()

            journal_digest = sha256(turn._record_anchor + encoded).digest()
            observed = _SnapshotRead(identity, identity.namespace, journal_digest,
                                     result.revision, result.snapshot)
            yield observed, verify_owner
