"""Synthetic DPAPI adversaries and opt-in native protection of fixture bytes."""
from __future__ import annotations

from itertools import count
import os
import sys
import unittest
from unittest.mock import patch

from nayeon.memory import windows_journal_protection as journal
from nayeon.memory import windows_snapshot_protection as snapshot
from nayeon.memory.mutation_journal import (
    MutationAuditV1,
    MutationEvidenceV1,
    MutationJournalV1,
    MutationKind,
    MutationStage,
    encode_mutation_journal_v1,
)
from tests.test_personal_memory_windows_snapshot_protection import _FakeDpapi, _resolved


_OWNER = "34" * 16
_CONTEXT = b"c" * 32
_PARENT = b"p" * 32
_NATIVE = sys.platform == "win32" and os.environ.get("NAYEON_JOURNAL_NATIVE_FIXTURE") == "1"


def _flip(data, index):
    damaged = bytearray(data)
    damaged[index] ^= 1
    return bytes(damaged)


def _states(owner):
    zero = MutationJournalV1(owner)
    audit = MutationAuditV1("ab" * 16, MutationKind.SAVE, MutationStage.INTENT)
    intent = zero.claim(audit, MutationEvidenceV1("cd" * 32, b"a" * 32, b"b" * 32))
    return zero, intent, intent.finish(MutationStage.APPLIED)


class WindowsJournalProtectionTests(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeDpapi()
        self.enterContext(patch.object(journal.sys, "platform", "win32"))
        self.owner = self.enterContext(patch.object(snapshot, "resolve_current_windows_memory_owner_v1",
                                                    return_value=_resolved(_OWNER)))
        self.loader = self.enterContext(patch.object(snapshot, "_WindowsDpapi", return_value=self.fake))
        self.randomness = count(1)
        self.random = self.enterContext(patch.object(journal, "urandom", side_effect=self._random))

    def _random(self, size):
        return next(self.randomness).to_bytes(size, "little")

    def _sealed_state(self, state=None, predecessor=_PARENT):
        if state is None:
            state = _states(_OWNER)[1]
        encoded = encode_mutation_journal_v1(state)
        return journal._protect_state(encoded, predecessor, owner=_OWNER, context=_CONTEXT)

    def _sealed_key(self):
        return journal._protect_new_key(owner=_OWNER, context=_CONTEXT)

    def _open_state(self, envelope, *, owner=_OWNER, context=_CONTEXT):
        return journal._unprotect_state(envelope, owner=owner, context=context)

    def _open_key(self, envelope, *, owner=_OWNER, context=_CONTEXT):
        return journal._unprotect_key(envelope, owner=owner, context=context)

    def test_exact_canonical_bytes_and_predecessor_round_trip(self):
        for state in _states(_OWNER):
            with self.subTest(revision=state.revision):
                predecessor = _PARENT if state.revision else bytes(32)
                wire = self._sealed_state(state, predecessor)
                encoded = encode_mutation_journal_v1(state)
                self.assertTrue(self._open_state(wire) == (encoded, predecessor))
                self.assertNotIn(b"NYMEMJNL", wire)
                self.assertLessEqual(len(wire), journal.MAX_WINDOWS_JOURNAL_ENVELOPE_BYTES)
        self.assertTrue(all(call[-1] == 1 and call[1] is None for call in self.fake.calls))

    def test_commitment_key_has_separate_purpose_and_random_draw(self):
        first, second = self._sealed_key(), self._sealed_key()
        first_key, second_key = self._open_key(first), self._open_key(second)
        try:
            self.assertTrue(first_key == (1).to_bytes(32, "little"))
            self.assertTrue(second_key == (3).to_bytes(32, "little"))
            self.assertFalse(bytes(first_key) in first)
            self.assertTrue(first != second)
        finally:
            snapshot._wipe(first_key)
            snapshot._wipe(second_key)
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(first)
        with self.assertRaises(journal._ProtectionRefused):
            self._open_key(self._sealed_state())
        self.assertNotEqual(self.fake.calls[0][2], self.fake.calls[-1][2])

    def test_wrong_owner_context_and_account_fail_closed(self):
        wire = self._sealed_state()
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(wire, context=b"d" * 32)
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(wire, owner="56" * 16)
        self.owner.return_value = _resolved("56" * 16)
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(wire, owner="56" * 16)
        self.owner.return_value = _resolved(_OWNER)
        self.fake.account = b"synthetic-account-b"
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(wire)

    def test_owner_change_after_native_decryption_returns_no_payload(self):
        wire = self._sealed_state()
        self.owner.side_effect = [_resolved(_OWNER), _resolved(_OWNER), _resolved("56" * 16)]
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(wire)
        self.assertFalse(self.fake.buffers)

    def test_outer_framing_and_scope_fail_before_native_decryption(self):
        wire = self._sealed_state()
        flags_offset = journal._HEADER.size + snapshot._CLASSIC_DPAPI_HEADER.size - 4
        self.fake.calls.clear()
        for invalid in (bytearray(wire), wire[:-1], wire + b"\0", _flip(wire, 0), _flip(wire, 8),
                        _flip(wire, 9), _flip(wire, 10), _flip(wire, journal._HEADER.size),
                        wire[:flags_offset] + b"\x04\0\0\0" + wire[flags_offset + 4:],
                        b"z" * (journal.MAX_WINDOWS_JOURNAL_ENVELOPE_BYTES + 1)):
            with self.assertRaises(journal._ProtectionRefused):
                self._open_state(invalid)
        self.assertEqual(self.fake.calls, [])

    def test_corrupted_success_tag_and_ciphertext_are_all_refused(self):
        wire = self._sealed_state()
        blob = wire[journal._HEADER.size:-32]
        plain = self.fake.wrapped[blob][2]
        self.fake.output_override = _flip(plain, -1)
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(wire)
        self.fake.output_override = plain
        for damaged in (_flip(wire, -1), _flip(wire, -33)):
            with self.assertRaises(journal._ProtectionRefused):
                self._open_state(damaged)
        self.assertFalse(self.fake.buffers)
        self.assertTrue(all(not any(freed) for freed in self.fake.frees))

    def test_even_authenticated_noncanonical_state_and_key_are_refused(self):
        zero, intent, _ = _states(_OWNER)
        malformed = journal._seal(bytearray(bytes(32) + encode_mutation_journal_v1(intent)),
                                  _OWNER, _CONTEXT, journal._STATE)
        for wire in (malformed, journal._seal(bytearray(_PARENT + encode_mutation_journal_v1(zero)),
                                             _OWNER, _CONTEXT, journal._STATE)):
            with self.assertRaises(journal._ProtectionRefused):
                self._open_state(wire)
        zero_key = journal._seal(bytearray(32), _OWNER, _CONTEXT, journal._KEY)
        with self.assertRaises(journal._ProtectionRefused):
            self._open_key(zero_key)
        self.loader.reset_mock()
        with self.assertRaises(journal._ProtectionRefused):
            journal._protect_state(b"noncanonical", _PARENT, owner=_OWNER, context=_CONTEXT)
        self.loader.assert_not_called()

    def test_private_native_error_and_cleanup_failure_return_no_plaintext(self):
        wire = self._sealed_state()
        self.fake.raise_after_output = True
        with self.assertRaises(journal._ProtectionRefused) as caught:
            self._open_state(wire)
        self.assertEqual(caught.exception.args, ())
        self.assertFalse(self.fake.buffers)
        self.fake.raise_after_output = False
        self.fake.free_fails = True
        with self.assertRaises(journal._ProtectionRefused):
            self._open_state(wire)
        self.assertTrue(all(not any(freed) for freed in self.fake.frees))


@unittest.skipUnless(_NATIVE, "requires opt-in isolated Windows DPAPI fixture")
class NativeWindowsJournalProtectionFixtureTests(unittest.TestCase):
    def test_native_exact_payload_key_and_authenticated_domains(self):
        owner = snapshot._current_owner()
        encoded = encode_mutation_journal_v1(_states(owner)[1])
        envelope = journal._protect_state(encoded, _PARENT, owner=owner, context=_CONTEXT)
        self.assertTrue(journal._unprotect_state(envelope, owner=owner, context=_CONTEXT) == (encoded, _PARENT))
        protected_key = journal._protect_new_key(owner=owner, context=_CONTEXT)
        key = journal._unprotect_key(protected_key, owner=owner, context=_CONTEXT)
        try:
            self.assertTrue(len(key) == 32 and any(key) and bytes(key) not in protected_key)
        finally:
            snapshot._wipe(key)
        for damaged, context in ((_flip(envelope, -1), _CONTEXT), (envelope, b"d" * 32),
                                 (protected_key, _CONTEXT)):
            with self.assertRaises(journal._ProtectionRefused):
                journal._unprotect_state(damaged, owner=owner, context=context)
