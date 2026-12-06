"""Exercise the snapshot boundary with synthetic data and fake Win32 only."""

import ctypes
import hashlib
import hmac
import struct
import unittest
from unittest.mock import Mock, call, patch

from nayeon.memory import windows_snapshot_protection as protection
from nayeon.memory.contracts import DurableMemoryRecordV1, Sensitivity, SourceKind
from nayeon.memory.snapshot_codec import MAX_SNAPSHOT_JSON_BYTES, memory_snapshot_to_json_v1
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1
from nayeon.memory.windows_owner_identity import WindowsMemoryOwnerResultV1, WindowsMemoryOwnerStatus


_OWNER = "a" * 32
_OTHER_OWNER = "b" * 32
_TEXT = "synthetic orbit marker"
_KEY = b"k" * 32
_BINDING = b"nayeon.personal.memory.snapshot.dpapi\x00\x01" + bytes.fromhex(_OWNER)
_HEADER = struct.Struct("<8sBI")
_SCOPE_OFFSET = 40
_FAKE_CIPHER_SIZE = _SCOPE_OFFSET + 4 + 32
_TAG_SIZE = 32
_STATUS = protection.WindowsSnapshotProtectionStatus
_NATIVE_ADAPTER = protection._WindowsDpapi


def _resolved(owner=_OWNER):
    return WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.RESOLVED, owner)


def _synthetic_snapshot():
    record = DurableMemoryRecordV1(
        schema_version=1, record_id="1" * 32, owner_namespace=_OWNER,
        text=_TEXT, source=SourceKind.EXPLICIT_USER, source_reference="human-save",
        sensitivity=Sensitivity.ORDINARY, captured_at_utc=80, confirmed_at_utc=90,
        expires_at_utc=120, corrected_at_utc=None, revision=1,
    )
    return MemoryStorageSnapshotV1(_OWNER, (record,))


def _signed(ciphertext):
    return _HEADER.pack(b"NYMEMDP\x00", 1, len(ciphertext)) + ciphertext


def _flip(data, index):
    return data[:index] + bytes([data[index] ^ 1]) + data[index + 1:]


class _FakeDpapi:
    """Use opaque deterministic tokens and track native output ownership."""

    def __init__(self):
        self.wrapped = {}
        self.account = b"synthetic-account-a"
        self.calls = []
        self.buffers = {}
        self.frees = []
        self.output_override = None
        self.reported_size = None
        self.null_output = False
        self.fail_after_output = False
        self.raise_after_output = False
        self.size_unavailable = False
        self.size_raises = False
        self.free_fails = False
        self.free_raises = False
        self.scope_flags = 0

    def _call(self, operation, source, description, entropy, reserved, prompt, flags):
        def read(blob):
            value = ctypes.cast(blob, ctypes.POINTER(protection._DataBlob)).contents
            return ctypes.string_at(value.data, value.size)

        binding = read(entropy)
        self.calls.append((operation, description, binding, reserved, prompt, flags))
        return read(source), binding

    def _write(self, output, data):
        blob = ctypes.cast(output, ctypes.POINTER(protection._DataBlob)).contents
        blob.size = len(data) if self.reported_size is None else self.reported_size
        if not self.null_output:
            buffer = ctypes.create_string_buffer(data)
            blob.data = ctypes.addressof(buffer)
            self.buffers[blob.data] = buffer
        if self.raise_after_output:
            raise OSError("synthetic private DPAPI error")
        return not self.fail_after_output

    def protect(self, source, description, entropy, reserved, prompt, flags, output):
        data, binding = self._call("protect", source, description, entropy, reserved, prompt, flags)
        header = bytes.fromhex(
            "01000000d08c9ddf0115d1118c7a00c04fc297eb"
            "01000000112233445566778899aabbccddeeff00"
        ) + struct.pack("<I", self.scope_flags)
        token = header + hashlib.sha256(self.account + binding + data).digest()
        self.wrapped[token] = (self.account, binding, data)
        return self._write(output, token)

    def unprotect(self, source, description, entropy, reserved, prompt, flags, output):
        token, binding = self._call("unprotect", source, description, entropy, reserved, prompt, flags)
        if self.output_override is not None:
            return self._write(output, self.output_override)
        account, stored_binding, data = self.wrapped.get(token, (None, None, None))
        if self.account != account or binding != stored_binding:
            return False
        return self._write(output, data)

    def local_size(self, pointer):
        if self.size_raises:
            raise OSError("synthetic private allocation size error")
        return 0 if self.size_unavailable else len(self.buffers[pointer])

    def local_free(self, pointer):
        buffer = self.buffers[pointer]
        self.frees.append(bytes(buffer))
        if self.free_raises:
            raise OSError("synthetic private release error")
        if self.free_fails:
            return pointer
        del self.buffers[pointer]
        return None


class WindowsSnapshotProtectionTests(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeDpapi()
        self.enterContext(patch.object(protection.sys, "platform", "win32"))
        self.owner = self.enterContext(patch.object(
            protection, "resolve_current_windows_memory_owner_v1", return_value=_resolved(),
        ))
        self.load = self.enterContext(patch.object(
            protection, "_WindowsDpapi", return_value=self.fake,
        ))
        self.random = self.enterContext(patch.object(protection, "urandom", return_value=_KEY))

    def _protect(self, snapshot):
        return protection.protect_windows_memory_snapshot_v1(snapshot)

    def _unprotect(self, envelope):
        return protection.unprotect_windows_memory_snapshot_v1(envelope)

    def _make_envelope(self, snapshot=None):
        if snapshot is None:
            snapshot = _synthetic_snapshot()
        result = self._protect(snapshot)
        self.assertIs(result.status, _STATUS.OK)
        self.assertIs(type(result.envelope), bytes)
        return result.envelope

    def _refused(self, result, status):
        self.assertIs(result.status, status)
        if type(result) is protection.WindowsSnapshotProtectResultV1:
            self.assertIsNone(result.envelope)
        else:
            self.assertIsNone(result.snapshot)
        for secret in (_OWNER, _TEXT, "synthetic private"):
            self.assertNotIn(secret, repr(result))

    def test_exact_round_trip_empty_and_populated_with_only_ui_forbidden(self):
        for snapshot in (MemoryStorageSnapshotV1(_OWNER), _synthetic_snapshot()):
            with self.subTest(records=len(snapshot.records)):
                self.fake.calls.clear()
                self.owner.reset_mock()
                result = self._protect(snapshot)
                self.assertIs(result.status, _STATUS.OK)
                envelope = result.envelope
                self.assertEqual(self.owner.call_count, 3)
                magic, version, length = _HEADER.unpack_from(envelope)
                self.assertEqual((magic, version, length), (b"NYMEMDP\x00", 1, _FAKE_CIPHER_SIZE))
                cipher = envelope[_HEADER.size:-_TAG_SIZE]
                _, binding, plaintext = self.fake.wrapped[cipher]
                canonical_json = memory_snapshot_to_json_v1(snapshot, owner_namespace=_OWNER)
                self.assertEqual(binding, _BINDING)
                self.assertEqual(plaintext, _BINDING + struct.pack("<I", len(canonical_json))
                                 + _KEY + canonical_json)
                self.assertEqual(envelope[-_TAG_SIZE:],
                                 hmac.digest(_KEY, _signed(cipher) + canonical_json, "sha256"))
                self.assertNotIn(_KEY, envelope)
                self.assertNotIn(_OWNER.encode(), envelope)
                self.assertNotIn(_TEXT.encode(), envelope)
                self.assertNotIn("NYMEMDP", repr(result))
                reopened = self._unprotect(envelope)
                self.assertIs(reopened.status, _STATUS.OK)
                self.assertEqual(reopened.snapshot, snapshot)
                self.assertNotIn(_TEXT, repr(reopened))
                self.assertEqual(self.owner.call_count, 6)
                self.assertEqual(self.fake.calls, [
                    ("protect", None, _BINDING, None, None, 1),
                    ("unprotect", None, _BINDING, None, None, 1),
                ])
                self.assertFalse(self.fake.buffers)
                self.assertTrue(all(not any(data) for data in self.fake.frees))

    def test_new_protection_requests_fresh_random_key(self):
        self.random.side_effect = [_KEY, b"r" * 32]
        self.assertNotEqual(self._make_envelope(), self._make_envelope())
        self.assertEqual(self.random.call_count, 2)
        self.random.assert_called_with(32)

    def test_platform_and_public_authority_surface(self):
        with patch.object(protection.sys, "platform", "linux"):
            self._refused(self._protect(_synthetic_snapshot()), _STATUS.UNSUPPORTED_PLATFORM)
            self._refused(self._unprotect(b""), _STATUS.UNSUPPORTED_PLATFORM)
        for function, argument in ((protection.protect_windows_memory_snapshot_v1, _synthetic_snapshot()),
                                   (protection.unprotect_windows_memory_snapshot_v1, b"")):
            for kwargs in ({"owner_namespace": _OWNER}, {"adapter": self.fake}, {"path": "synthetic"}):
                with self.assertRaises(TypeError):
                    function(argument, **kwargs)
        self.load.assert_not_called()
        self.owner.assert_not_called()

    def test_foreign_invalid_and_forged_snapshots_never_reach_dpapi(self):
        forged = _synthetic_snapshot()
        object.__setattr__(forged.records[0], "revision", True)

        class SnapshotSubclass(MemoryStorageSnapshotV1):
            __slots__ = ()

        for candidate in (MemoryStorageSnapshotV1(_OTHER_OWNER), object.__new__(MemoryStorageSnapshotV1),
                          forged, SnapshotSubclass(_OWNER), b"{}"):
            self._refused(self._protect(candidate), _STATUS.INVALID_SNAPSHOT)
        self.load.assert_not_called()
        self.random.assert_not_called()

    def test_malformed_outer_framing_is_rejected_before_owner_or_dpapi(self):
        envelope = self._make_envelope()
        self.load.reset_mock()
        self.owner.reset_mock()

        class BytesSubclass(bytes):
            pass

        for candidate in (None, BytesSubclass(envelope), bytearray(envelope), memoryview(envelope),
                          b"", envelope[:-1], envelope + b"x", _flip(envelope, 0), _flip(envelope, 8),
                          _flip(envelope, 9), b"x" * (protection.MAX_WINDOWS_SNAPSHOT_ENVELOPE_BYTES + 1),
                          _signed(b"x") + bytes(_TAG_SIZE)):
            self._refused(self._unprotect(candidate), _STATUS.INVALID_ENVELOPE)
        self.load.assert_not_called()
        self.owner.assert_not_called()

    def test_rejects_machine_scope_and_unknown_classic_profiles_before_unprotect(self):
        envelope = self._make_envelope()
        self.load.reset_mock()
        cipher = envelope[_HEADER.size:-_TAG_SIZE]
        canonical = memory_snapshot_to_json_v1(_synthetic_snapshot(), owner_namespace=_OWNER)
        self.fake.output_override = self.fake.wrapped[cipher][2]
        for flags in (0x04, 0x05, 0x20000000, 0x80000000):
            with self.subTest(flags=flags):
                changed = cipher[:_SCOPE_OFFSET] + struct.pack("<I", flags) + cipher[_SCOPE_OFFSET + 4:]
                signed = _signed(changed)
                forged_tag = hmac.digest(_KEY, signed + canonical, "sha256")
                self._refused(self._unprotect(signed + forged_tag), _STATUS.INVALID_ENVELOPE)
        for offset in (0, 4, 20):
            self._refused(self._unprotect(_signed(_flip(cipher, offset)) + envelope[-_TAG_SIZE:]),
                          _STATUS.INVALID_ENVELOPE)
        self.load.assert_not_called()
        self.fake.scope_flags = 4
        self._refused(self._protect(_synthetic_snapshot()), _STATUS.NATIVE_FAILURE)
        self.assertEqual([call[0] for call in self.fake.calls], ["protect", "protect"])
        self.assertTrue(all(not any(data) for data in self.fake.frees))

    def test_wrong_windows_account_and_foreign_inner_binding_are_refused(self):
        envelope = self._make_envelope()
        with patch.object(self.fake, "account", b"synthetic-account-b"):
            # Knowing the target's binding does not supply its DPAPI account.
            self._refused(self._unprotect(envelope), _STATUS.NATIVE_FAILURE)
            self.assertEqual(self.fake.calls[-1][2], _BINDING)
            forged_for_target = self._make_envelope()
        self._refused(self._unprotect(forged_for_target), _STATUS.NATIVE_FAILURE)
        self.owner.return_value = _resolved(_OTHER_OWNER)
        self._refused(self._unprotect(envelope), _STATUS.NATIVE_FAILURE)
        self.assertEqual(self.fake.calls[-1][2], _BINDING[:-16] + bytes.fromhex(_OTHER_OWNER))
        # Even a permissive native success may not admit another owner.
        cipher = envelope[_HEADER.size:-_TAG_SIZE]
        self.fake.output_override = self.fake.wrapped[cipher][2]
        self._refused(self._unprotect(envelope), _STATUS.INVALID_ENVELOPE)

    def test_impersonation_or_owner_change_at_each_boundary_refuses_output(self):
        envelope = self._make_envelope()
        impersonated = WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.IMPERSONATED)
        for function, argument in ((self._protect, _synthetic_snapshot()), (self._unprotect, envelope)):
            for reads, attempted in (
                ([impersonated], 0), ([_resolved(), impersonated], 0),
                ([_resolved(), _resolved(), impersonated], 1),
                ([_resolved(), _resolved(_OTHER_OWNER)], 0),
                ([_resolved(), _resolved(), _resolved(_OTHER_OWNER)], 1),
                ([_resolved("0" * 32)], 0),
            ):
                with self.subTest(function=function.__name__, attempted=attempted, reads=len(reads)):
                    self.owner.side_effect = reads
                    self.fake.calls.clear()
                    self._refused(function(argument), _STATUS.OWNER_REJECTED)
                    self.assertEqual(len(self.fake.calls), attempted)
                    self.assertFalse(self.fake.buffers)

    def test_native_authentication_failure_and_corrupted_success(self):
        envelope = self._make_envelope()
        ciphertext = envelope[_HEADER.size:-_TAG_SIZE]
        tag = envelope[-_TAG_SIZE:]
        changed = _signed(_flip(ciphertext, _SCOPE_OFFSET + 4)) + tag
        self._refused(self._unprotect(changed), _STATUS.NATIVE_FAILURE)
        plaintext = self.fake.wrapped[ciphertext][2]
        with patch.object(protection, "parse_memory_snapshot_json_v1") as parse:
            self.fake.output_override = plaintext
            for candidate in (changed, _signed(ciphertext + b"x") + tag,
                              _signed(_flip(ciphertext, _SCOPE_OFFSET)) + tag,
                              _flip(envelope, len(envelope) - 1)):
                self._refused(self._unprotect(candidate), _STATUS.INVALID_ENVELOPE)
            self.fake.output_override = plaintext.replace(b"orbit", b"coral")
            self._refused(self._unprotect(envelope), _STATUS.INVALID_ENVELOPE)
            self.fake.output_override = _flip(plaintext, len(_BINDING) + 4)
            self._refused(self._unprotect(envelope), _STATUS.INVALID_ENVELOPE)
            parse.assert_not_called()
        self.assertFalse(self.fake.buffers)
        self.assertTrue(all(not any(data) for data in self.fake.frees))

    def test_recovered_length_and_native_output_limits_precede_json_parsing(self):
        envelope = self._make_envelope()
        plaintext = self.fake.wrapped[envelope[_HEADER.size:-_TAG_SIZE]][2]
        for length in (0, 1, MAX_SNAPSHOT_JSON_BYTES + 1):
            self.fake.output_override = (_BINDING + struct.pack("<I", length)
                                         + plaintext[len(_BINDING) + 4:])
            with patch.object(protection, "parse_memory_snapshot_json_v1") as parse:
                self._refused(self._unprotect(envelope), _STATUS.INVALID_ENVELOPE)
                parse.assert_not_called()
        self.fake.output_override = plaintext + bytes(MAX_SNAPSHOT_JSON_BYTES)
        with patch.object(protection, "parse_memory_snapshot_json_v1") as parse:
            self._refused(self._unprotect(envelope), _STATUS.NATIVE_FAILURE)
            parse.assert_not_called()
        self.assertFalse(self.fake.buffers)

    def test_valid_tag_cannot_admit_noncanonical_or_foreign_snapshot_json(self):
        envelope = self._make_envelope()
        signed = envelope[:-_TAG_SIZE]
        canonical = memory_snapshot_to_json_v1(_synthetic_snapshot(), owner_namespace=_OWNER)
        for hostile in (canonical + b"\n", canonical.replace(b":1,", b": 1,"),
                        canonical.replace(_OWNER.encode(), _OTHER_OWNER.encode()),
                        canonical.replace(_TEXT.encode(), b"\xff")):
            self.fake.output_override = _BINDING + struct.pack("<I", len(hostile)) + _KEY + hostile
            correctly_tagged = signed + hmac.digest(_KEY, signed + hostile, "sha256")
            self._refused(self._unprotect(correctly_tagged), _STATUS.INVALID_ENVELOPE)
        self.assertTrue(all(not any(data) for data in self.fake.frees))

    def test_native_false_exception_null_and_bad_reported_sizes_fail_closed(self):
        for name, value, has_buffer, wiped in (
            ("fail_after_output", True, True, True), ("raise_after_output", True, True, True),
            ("null_output", True, False, False), ("reported_size", 0, True, True),
            ("reported_size", _FAKE_CIPHER_SIZE + 2, True, True),
            ("reported_size", 0xFFFFFFFF, True, True),
            ("size_unavailable", True, True, False), ("size_raises", True, True, False),
        ):
            with self.subTest(failure=name, value=value), patch.object(self.fake, name, value):
                self.fake.frees.clear()
                self._refused(self._protect(_synthetic_snapshot()), _STATUS.NATIVE_FAILURE)
                self.assertEqual(len(self.fake.frees), int(has_buffer))
                if has_buffer:
                    self.assertEqual(not any(self.fake.frees[0]), wiped)
                self.assertFalse(self.fake.buffers)

    def test_plaintext_and_key_wiped_on_success_and_cleanup_failure(self):
        with patch.object(protection, "_wipe", wraps=protection._wipe) as wipe:
            envelope = self._make_envelope()
            self.assertIs(self._unprotect(envelope).status, _STATUS.OK)
            self.assertEqual(wipe.call_count, 4)
            self.assertTrue(all(not any(call.args[0]) for call in wipe.call_args_list))
        for failure in ("free_fails", "free_raises"):
            with self.subTest(failure=failure), patch.object(self.fake, failure, True), \
                    patch.object(protection, "_wipe", wraps=protection._wipe) as wipe:
                self.fake.frees.clear()
                self._refused(self._unprotect(envelope), _STATUS.CLEANUP_FAILED)
                self.assertEqual(len(self.fake.frees), 1)
                self.assertFalse(any(self.fake.frees[0]))
                wipe.assert_called_once()
                self.assertFalse(any(wipe.call_args.args[0]))

    def test_unavailable_adapter_and_random_failure_are_sanitized(self):
        self.load.side_effect = OSError("synthetic private loader error")
        self._refused(self._protect(_synthetic_snapshot()), _STATUS.UNAVAILABLE)
        self.random.assert_not_called()
        self.load.side_effect = None
        self.random.side_effect = OSError("synthetic private randomness error")
        self._refused(self._protect(_synthetic_snapshot()), _STATUS.NATIVE_FAILURE)
        self.assertFalse(self.fake.calls)

    def test_native_free_is_attempted_even_if_wiping_the_native_output_fails(self):
        envelope = self._make_envelope()
        self.fake.frees.clear()
        memset = ctypes.memset

        def fail_for_native_output(target, value, count):
            if type(target) is int:
                raise OSError("synthetic private wipe error")
            return memset(target, value, count)

        with patch.object(protection.ctypes, "memset", side_effect=fail_for_native_output):
            self._refused(self._unprotect(envelope), _STATUS.CLEANUP_FAILED)
        self.assertEqual(len(self.fake.frees), 1)
        self.assertFalse(self.fake.buffers)

    def test_native_loader_uses_fixed_system_dlls_and_pointer_sized_cleanup(self):
        crypt = Mock()
        kernel = Mock()
        with patch.object(protection.ctypes, "WinDLL", side_effect=[crypt, kernel], create=True) as dll:
            adapter = _NATIVE_ADAPTER()
        self.assertEqual(dll.call_args_list, [
            call("crypt32.dll", use_last_error=True, winmode=0x0800),
            call("kernel32.dll", use_last_error=True, winmode=0x0800),
        ])
        blob = ctypes.POINTER(protection._DataBlob)
        pointer = ctypes.c_void_p
        shared_args = (blob, pointer, pointer, ctypes.c_uint32, blob)
        self.assertIs(adapter.protect, crypt.CryptProtectData)
        self.assertIs(adapter.unprotect, crypt.CryptUnprotectData)
        self.assertEqual(adapter.protect.argtypes, (blob, ctypes.c_wchar_p, *shared_args))
        self.assertEqual(adapter.unprotect.argtypes, (blob, ctypes.POINTER(pointer), *shared_args))
        self.assertIs(adapter.protect.restype, ctypes.c_int32)
        self.assertIs(adapter.unprotect.restype, ctypes.c_int32)
        self.assertIs(adapter.local_size, kernel.LocalSize)
        self.assertEqual(adapter.local_size.argtypes, (pointer,))
        self.assertIs(adapter.local_size.restype, ctypes.c_size_t)
        self.assertIs(adapter.local_free, kernel.LocalFree)
        self.assertEqual(adapter.local_free.argtypes, (pointer,))
        self.assertIs(adapter.local_free.restype, pointer)


if __name__ == "__main__":
    unittest.main()
