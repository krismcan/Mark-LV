"""Exercise the owner resolver with synthetic Win32 token evidence only."""

import ctypes
from ctypes import wintypes as w
import struct
import unittest
from unittest.mock import patch

from nayeon.config.presentation import AssistantPresentationIdentity, UserPresentationProfile
from nayeon.memory.consent_draft import build_memory_consent_draft_v1
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1
from nayeon.memory import windows_owner_identity as identity


def _synthetic_sid(rid=4004):
    return b"\x01\x05\x00\x00\x00\x00\x00\x05" + struct.pack("<5I", 21, 1001, 2002, 3003, rid)


_SID = _synthetic_sid()
_NAMESPACE = "63560383b8fa2bfd4d1bbc9e9d960306"
_PROCESS = w.HANDLE(-1).value
_THREAD = w.HANDLE(-2).value
_PROCESS_TOKEN = 124
_THREAD_TOKEN = 128
_STATUS = identity.WindowsMemoryOwnerStatus


def _write_value(out, value_type, value):
    ctypes.cast(out, ctypes.POINTER(value_type))[0] = value


class _FakeTokenApi:
    def __init__(self, sid=_SID):
        self.sid = sid
        self.probes = [1008, 1008]
        self.last_error = 1008
        self.process_opens = True
        self.process_token = _PROCESS_TOKEN
        self.token_type = 1
        self.type_length = ctypes.sizeof(ctypes.c_int)
        self.user_offset = ctypes.sizeof(identity._TokenUser)
        self.user_length = None
        self.attributes = 0
        self.sid_valid = True
        self.failed_query = None
        self.bad_close = None
        self.calls = []
        self.user_buffer = None

    def current_process(self):
        self.calls.append("current process")
        return _PROCESS

    def current_thread(self):
        self.calls.append("current thread")
        return _THREAD

    def set_last_error(self, code):
        self.last_error = code

    def get_last_error(self):
        return self.last_error

    def open_thread_token(self, thread, access, open_as_self, out):
        self.calls.append(("thread token", thread, access, open_as_self))
        probe = self.probes.pop(0)
        if probe == "present":
            _write_value(out, w.HANDLE, _THREAD_TOKEN)
            return True
        if probe is not None:
            self.last_error = probe
        return False

    def open_process_token(self, process, access, out):
        self.calls.append(("process token", process, access))
        if self.process_opens:
            _write_value(out, w.HANDLE, self.process_token)
        return self.process_opens

    def token_information(self, token, kind, out, capacity, returned):
        self.calls.append(("query", token.value, kind))
        if kind == self.failed_query:
            return False
        if kind == 8:
            _write_value(out, ctypes.c_int, self.token_type)
            _write_value(returned, w.DWORD, self.type_length)
        elif kind == 1:
            self.user_buffer = out
            buffer = ctypes.cast(out, ctypes.POINTER(identity._TokenUserBuffer)).contents
            base = ctypes.addressof(buffer)
            pointer = base + self.user_offset if self.user_offset is not None else 0
            length = ctypes.sizeof(identity._TokenUser) + len(self.sid)
            if (self.user_offset is not None and ctypes.sizeof(identity._TokenUser)
                    <= self.user_offset <= capacity - len(self.sid)):
                ctypes.memmove(pointer, self.sid, len(self.sid))
                length = self.user_offset + len(self.sid)
            buffer.user.sid = pointer
            buffer.user.attributes = self.attributes
            _write_value(returned, w.DWORD, length if self.user_length is None else self.user_length)
        else:
            raise AssertionError("Unexpected token information class")
        return True

    def is_valid_sid(self, pointer):
        self.calls.append("validate SID")
        return self.sid_valid

    def close_handle(self, token):
        self.calls.append(("close", token.value))
        return token.value != self.bad_close


class WindowsMemoryOwnerTests(unittest.TestCase):
    def assert_refused(self, result, status):
        self.assertIs(result.status, status)
        self.assertIsNone(result.owner_namespace)

    def assert_sid_buffer_cleared(self, fake):
        size = ctypes.sizeof(identity._TokenUserBuffer)
        self.assertIsNotNone(fake.user_buffer)
        self.assertEqual(ctypes.string_at(fake.user_buffer, size), bytes(size))

    def test_resolves_only_current_primary_process_token_with_query_access(self):
        fake = _FakeTokenApi()
        result = identity._resolve_owner(fake)
        self.assertIs(result.status, _STATUS.RESOLVED)
        self.assertEqual(result.owner_namespace, _NAMESPACE)
        self.assertNotIn(_NAMESPACE, repr(result))
        self.assertEqual(MemoryStorageSnapshotV1(result.owner_namespace).owner_namespace, _NAMESPACE)
        self.assertEqual(fake.calls, [
            "current thread", ("thread token", _THREAD, 8, True),
            "current process", ("process token", _PROCESS, 8),
            ("query", _PROCESS_TOKEN, 8), ("query", _PROCESS_TOKEN, 1), "validate SID",
            ("close", _PROCESS_TOKEN), "current thread", ("thread token", _THREAD, 8, True),
        ])
        self.assert_sid_buffer_cleared(fake)

    def test_same_sid_is_stable_across_handles_and_token_attributes(self):
        first = identity._resolve_owner(_FakeTokenApi())
        fake = _FakeTokenApi()
        fake.process_token = 132
        fake.attributes = 4
        fake.user_offset += 4
        self.assertEqual(identity._resolve_owner(fake), first)

    def test_different_sid_yields_different_namespace(self):
        result = identity._resolve_owner(_FakeTokenApi(_synthetic_sid(4005)))
        self.assertIs(result.status, _STATUS.RESOLVED)
        self.assertNotEqual(result.owner_namespace, _NAMESPACE)

    def test_malformed_or_unauthenticated_sid_is_refused_and_token_closed(self):
        for sid in (
            b"", b"\x02" + _SID[1:], _SID[:1] + b"\x00" + _SID[2:],
            _SID[:1] + b"\x10" + _SID[2:], _SID[:-1],
            b"\x01\x01" + bytes(10),  # Null SID.
            b"\x01\x01\x00\x00\x00\x00\x00\x05\x07\x00\x00\x00",  # Anonymous Logon.
        ):
            with self.subTest(sid=sid):
                fake = _FakeTokenApi(sid)
                self.assert_refused(identity._resolve_owner(fake), _STATUS.MALFORMED_IDENTITY)
                self.assertNotIn("validate SID", fake.calls)
                self.assertEqual(fake.calls[-1], ("close", _PROCESS_TOKEN))
                self.assert_sid_buffer_cleared(fake)

    def test_malformed_token_user_bounds_refused_before_native_sid_validation(self):
        header = ctypes.sizeof(identity._TokenUser)
        capacity = ctypes.sizeof(identity._TokenUserBuffer)
        for offset, reported in ((None, None), (-4, None), (0, None), (header + 1, None),
                                 (capacity, None), (header, 0), (header, capacity + 1)):
            with self.subTest(offset=offset, reported=reported):
                fake = _FakeTokenApi()
                fake.user_offset = offset
                fake.user_length = reported
                self.assert_refused(identity._resolve_owner(fake), _STATUS.MALFORMED_IDENTITY)
                self.assertNotIn("validate SID", fake.calls)
                self.assertEqual(fake.calls[-1], ("close", _PROCESS_TOKEN))

    def test_native_sid_validation_can_refuse_well_formed_bytes(self):
        fake = _FakeTokenApi()
        fake.sid_valid = False
        self.assert_refused(identity._resolve_owner(fake), _STATUS.MALFORMED_IDENTITY)
        self.assertEqual(fake.calls[-2:], ["validate SID", ("close", _PROCESS_TOKEN)])

    def test_non_windows_does_not_load_native_adapter(self):
        with patch.object(identity.sys, "platform", "linux"), patch.object(identity, "_WindowsTokenApi") as load:
            self.assert_refused(identity.resolve_current_windows_memory_owner_v1(), _STATUS.UNSUPPORTED_PLATFORM)
        load.assert_not_called()

    def test_missing_native_support_has_sanitized_unavailable_result(self):
        for error in (OSError("private native detail"), AttributeError("private export detail")):
            with self.subTest(error=type(error)), patch.object(identity.sys, "platform", "win32"), \
                    patch.object(identity, "_WindowsTokenApi", side_effect=error):
                result = identity.resolve_current_windows_memory_owner_v1()
                self.assert_refused(result, _STATUS.UNAVAILABLE)
                self.assertNotIn("private", repr(result))

    def test_failed_process_open_has_no_token_to_release(self):
        fake = _FakeTokenApi()
        fake.process_opens = False
        self.assert_refused(identity._resolve_owner(fake), _STATUS.NATIVE_FAILURE)
        self.assertEqual(fake.calls[-1], ("process token", _PROCESS, 8))

    def test_native_query_failures_close_the_process_token(self):
        for failed_query in (8, 1):
            with self.subTest(failed_query=failed_query):
                fake = _FakeTokenApi()
                fake.failed_query = failed_query
                self.assert_refused(identity._resolve_owner(fake), _STATUS.NATIVE_FAILURE)
                self.assertEqual(fake.calls[-1], ("close", _PROCESS_TOKEN))
        fake = _FakeTokenApi()
        with patch.object(fake, "is_valid_sid", side_effect=OSError("private native detail")):
            result = identity._resolve_owner(fake)
        self.assert_refused(result, _STATUS.NATIVE_FAILURE)
        self.assertNotIn("private", repr(result))
        self.assertEqual(fake.calls[-1], ("close", _PROCESS_TOKEN))
        self.assert_sid_buffer_cleared(fake)

    def test_process_handle_and_token_type_must_be_verified(self):
        for invalid in (None, _PROCESS, _THREAD, w.HANDLE(-4).value):
            with self.subTest(invalid=invalid):
                fake = _FakeTokenApi()
                fake.process_token = invalid
                self.assert_refused(identity._resolve_owner(fake), _STATUS.NATIVE_FAILURE)
                self.assertEqual(fake.calls[-1], ("process token", _PROCESS, 8))
        fake = _FakeTokenApi()
        fake.type_length -= 1
        self.assert_refused(identity._resolve_owner(fake), _STATUS.NATIVE_FAILURE)
        self.assertEqual(fake.calls[-1], ("close", _PROCESS_TOKEN))
        fake = _FakeTokenApi()
        fake.token_type = 2  # Impersonation token returned in place of a primary token.
        self.assert_refused(identity._resolve_owner(fake), _STATUS.WRONG_TOKEN_TYPE)
        self.assertEqual(fake.calls[-2:], [("query", _PROCESS_TOKEN, 8), ("close", _PROCESS_TOKEN)])

    def test_any_thread_token_is_refused_without_reading_its_sid(self):
        fake = _FakeTokenApi()
        fake.probes = ["present"]  # Presence suffices, including a same-account token.
        self.assert_refused(identity._resolve_owner(fake), _STATUS.IMPERSONATED)
        self.assertEqual(fake.calls, ["current thread", ("thread token", _THREAD, 8, True),
                                      ("close", _THREAD_TOKEN)])

    def test_thread_token_appearing_during_read_invalidates_result(self):
        fake = _FakeTokenApi()
        fake.probes = [1008, "present"]
        self.assert_refused(identity._resolve_owner(fake), _STATUS.IMPERSONATED)
        self.assertEqual(fake.calls[-4:], [("close", _PROCESS_TOKEN), "current thread",
                                          ("thread token", _THREAD, 8, True), ("close", _THREAD_TOKEN)])

    def test_ambiguous_thread_error_refused_at_either_probe(self):
        for code in (5, 1347, None):  # Access denied, anonymous token, no fresh last error.
            for probes in ([code], [1008, code]):
                with self.subTest(probes=probes):
                    fake = _FakeTokenApi()
                    fake.probes = list(probes)
                    self.assert_refused(identity._resolve_owner(fake), _STATUS.NATIVE_FAILURE)
                    self.assertEqual(fake.calls.count(("close", _PROCESS_TOKEN)), len(probes) - 1)

    def test_cleanup_failure_refuses_identity_without_retry(self):
        for token, probes in ((_PROCESS_TOKEN, [1008, 1008]), (_THREAD_TOKEN, ["present"])):
            with self.subTest(token=token):
                fake = _FakeTokenApi()
                fake.probes = probes
                fake.bad_close = token
                self.assert_refused(identity._resolve_owner(fake), _STATUS.CLEANUP_FAILED)
                self.assertEqual(fake.calls.count(("close", token)), 1)
        fake = _FakeTokenApi()
        fake.failed_query = 1
        with patch.object(fake, "close_handle", side_effect=OSError("private close detail")) as close:
            self.assert_refused(identity._resolve_owner(fake), _STATUS.CLEANUP_FAILED)
        close.assert_called_once()

    def test_labels_and_environment_cannot_supply_owner_or_adapter(self):
        spoof = "a" * 32
        draft = build_memory_consent_draft_v1("clear", {"owner_namespace": spoof}, expected_owner_namespace=spoof)
        user = UserPresentationProfile(display_name=draft.owner_namespace)
        assistant = AssistantPresentationIdentity(display_name=spoof, wake_name=spoof)
        fake = _FakeTokenApi()
        with patch.object(identity.sys, "platform", "win32"), \
                patch("os.environ", {"USERNAME": spoof, "USERPROFILE": spoof, "USER_SID": spoof}), \
                patch.object(identity, "_WindowsTokenApi", return_value=fake) as load:
            for kwargs in ({"sid": _SID}, {"adapter": fake}, {"owner_namespace": draft.owner_namespace},
                           {"display_name": user.display_name}, {"model_text": assistant.display_name}):
                with self.subTest(kwargs=tuple(kwargs)), self.assertRaises(TypeError):
                    identity.resolve_current_windows_memory_owner_v1(**kwargs)
            with self.assertRaises(TypeError):
                identity.resolve_current_windows_memory_owner_v1(_SID)
            load.assert_not_called()
            self.assertEqual(identity.resolve_current_windows_memory_owner_v1().owner_namespace, _NAMESPACE)
        load.assert_called_once_with()
