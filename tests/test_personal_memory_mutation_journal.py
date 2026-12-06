"""Pure V1 journal framing and comparison evidence over synthetic Memory."""
from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
import unittest

from nayeon.memory.contracts import DurableMemoryRecordV1, MemoryContractError, Sensitivity, SourceKind
from nayeon.memory.mutation_journal import (
    MAX_JOURNAL_BYTES,
    MutationAuditV1,
    MutationEvidenceV1,
    MutationJournalV1,
    MutationKind,
    MutationStage,
    decode_mutation_journal_v1,
    encode_mutation_journal_v1,
    snapshot_commitment_v1,
)
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1


_OWNER = "a" * 32
_OTHER = "b" * 32
_OPERATION_ID = "c" * 32
_RECORD_ID = "d" * 32
_TEXT = "Synthetic planetarium preference"
_REVISION = "e" * 64
_KEY = b"k" * 32


class MutationJournalCodecTests(unittest.TestCase):
    def setUp(self):
        self.initial = MutationJournalV1(_OWNER)
        self.audit = MutationAuditV1(_OPERATION_ID, MutationKind.SAVE, MutationStage.INTENT)
        self.record = DurableMemoryRecordV1(
            1, _RECORD_ID, _OWNER, _TEXT, SourceKind.EXPLICIT_USER, "human-save",
            Sensitivity.ORDINARY, 90, 100, 120, None, 1,
        )
        self.empty = MemoryStorageSnapshotV1(_OWNER)
        self.snapshot = MemoryStorageSnapshotV1(_OWNER, (self.record,))
        self.evidence = MutationEvidenceV1(None, self.mac(self.empty), self.mac(self.snapshot))
        self.intent = self.initial.claim(self.audit, self.evidence)

    def mac(self, snapshot, *, key=_KEY, audit=None, revision=None, owner=_OWNER):
        return snapshot_commitment_v1(key, owner_namespace=owner, audit=audit or self.audit,
                                      prior_revision=revision, snapshot=snapshot)

    def decode(self, blob, owner=_OWNER):
        return decode_mutation_journal_v1(blob, owner_namespace=owner)

    def test_canonical_initialized_pending_and_terminal_states(self):
        self.assertEqual(encode_mutation_journal_v1(self.initial),
                         b"NYMEMJNL\x01" + bytes.fromhex(_OWNER) + bytes(8))
        self.assertEqual(len(encode_mutation_journal_v1(self.intent)), MAX_JOURNAL_BYTES)
        states = [self.initial, self.intent]
        states.extend(self.intent.finish(stage) for stage in MutationStage if stage is not MutationStage.INTENT)
        for state in states:
            with self.subTest(revision=state.revision):
                wire = encode_mutation_journal_v1(state)
                self.assertEqual(self.decode(wire), state)
                self.assertEqual(encode_mutation_journal_v1(self.decode(wire)), wire)
                if state.revision == 2:
                    self.assertIsNone(state.evidence)
                    self.assertLess(len(wire), MAX_JOURNAL_BYTES)

    def test_absence_distinct_from_even_an_all_zero_present_revision(self):
        present = self.initial.claim(self.audit, replace(self.evidence, prior_revision="0" * 64))
        self.assertNotEqual(encode_mutation_journal_v1(present), encode_mutation_journal_v1(self.intent))
        self.assertEqual(self.decode(encode_mutation_journal_v1(present)).evidence.prior_revision, "0" * 64)
        self.assertIsNone(self.decode(encode_mutation_journal_v1(self.intent)).evidence.prior_revision)
        self.assertNotEqual(self.mac(self.empty), self.mac(self.empty, revision="0" * 64))

    def test_rejects_missing_corrupt_foreign_noncanonical_or_unbounded_wire(self):
        wire = encode_mutation_journal_v1(self.intent)
        invalid = (
            None, bytearray(wire), b"", wire + b"\x00", wire[:-1], wire[:51], bytes(10_000),
            b"?" + wire[1:], wire[:8] + b"\x02" + wire[9:],
            wire[:33] + bytes(16) + wire[49:],  # Invalid operation ID.
            wire[:49] + b"\xff" + wire[50:],  # Unknown operation.
            wire[:50] + b"\xff" + wire[51:],  # Unknown stage.
            wire[:50] + b"\x02" + wire[51:],  # Terminal with evidence.
            wire[:51] + b"\x02" + wire[52:],  # Invalid presence bit.
            wire[:52] + b"\x01" + wire[53:],  # Noncanonical absent revision.
            wire[:-32] + wire[-64:-32],       # Equal comparison evidence.
        )
        for index, blob in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(MemoryContractError):
                self.decode(blob)
        with self.assertRaises(MemoryContractError):
            self.decode(wire, _OTHER)

    def test_refuses_illegal_state_transitions_and_revision_exhaustion(self):
        terminal = self.intent.finish(MutationStage.APPLIED)
        cases = (
            lambda: MutationJournalV1(_OWNER, True),
            lambda: MutationJournalV1(_OWNER, -1),
            lambda: MutationJournalV1(_OWNER, 1 << 64),
            lambda: MutationJournalV1(_OWNER, 0, self.audit, self.evidence),
            lambda: MutationJournalV1(_OWNER, 1, self.audit),
            lambda: MutationJournalV1(_OWNER, 2, self.audit, self.evidence),
            lambda: MutationAuditV1(_OPERATION_ID, 1, MutationStage.INTENT),
            lambda: MutationAuditV1(_OPERATION_ID, MutationKind.SAVE, 1),
            lambda: replace(self.evidence, prior_revision="E" * 64),
            lambda: replace(self.evidence, prior_commitment=bytearray(32)),
            lambda: replace(self.evidence, prior_commitment=b"short"),
            lambda: self.intent.claim(self.audit, self.evidence),
            lambda: self.initial.finish(MutationStage.APPLIED),
            lambda: self.intent.finish(MutationStage.INTENT),
            lambda: terminal.claim(self.audit, self.evidence),
            lambda: replace(terminal, revision=(1 << 64) - 2).claim(
                replace(self.audit, operation_id=_OTHER), self.evidence),
        )
        for index, construct in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(MemoryContractError):
                construct()

    def test_commitment_is_bound_to_key_owner_operation_revision_and_full_snapshot(self):
        expected = self.mac(self.snapshot)
        self.assertEqual(expected, self.mac(self.snapshot))
        for value in (
            self.mac(self.snapshot, key=b"j" * 32),
            self.mac(self.snapshot, audit=replace(self.audit, operation_id=_OTHER)),
            self.mac(self.snapshot, audit=replace(self.audit, operation=MutationKind.CORRECT)),
            self.mac(self.snapshot, revision=_REVISION),
            self.mac(MemoryStorageSnapshotV1(_OTHER, (replace(self.record, owner_namespace=_OTHER),)),
                     owner=_OTHER),
            self.mac(MemoryStorageSnapshotV1(_OWNER, (replace(self.record, expires_at_utc=121),))),
            self.mac(MemoryStorageSnapshotV1(_OWNER, (replace(self.record, record_id=_OTHER),))),
            self.mac(MemoryStorageSnapshotV1(_OWNER, (replace(self.record, text="Another preference"),))),
        ):
            self.assertNotEqual(expected, value)
        with self.assertRaises(MemoryContractError):
            self.mac(self.snapshot, owner=_OTHER)
        with self.assertRaises(MemoryContractError):
            self.mac(self.snapshot, key=bytes(32))

    def test_audit_metadata_has_no_account_or_comparison_evidence(self):
        evidence = replace(self.evidence, prior_revision=_REVISION)
        state = self.initial.claim(self.audit, evidence)
        encoded = encode_mutation_journal_v1(state)
        self.assertEqual(set(asdict(state.audit)), {"operation_id", "operation", "stage"})
        audit_text = repr(state.audit)
        for private in (_TEXT, _OWNER, _RECORD_ID, _REVISION, "human-save",
                        evidence.prior_commitment.hex(), evidence.target_commitment.hex()):
            self.assertNotIn(private, audit_text)
        for plaintext in (_TEXT.encode(), bytes.fromhex(_RECORD_ID), b"human-save", _KEY,
                          hashlib.sha256(_TEXT.encode()).digest()):
            self.assertNotIn(plaintext, encoded)
        self.assertNotIn(_REVISION, repr(state))
        self.assertNotIn(_REVISION, repr(evidence))


if __name__ == "__main__":
    unittest.main()
