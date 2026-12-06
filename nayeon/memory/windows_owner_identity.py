"""Resolve a local Memory namespace from the current Windows process token.

Trusted hosts must obtain the binding directly from the no-argument resolver.
The result labels a Windows account at the time of the read. It conveys no
human identity, consent, policy decision, or authority to access persistence.
It does not inspect a profile, prove its ownership, or bind a later operation.
The namespace is an opaque identifier for local use, not a secret or proof of
origin when supplied as data. This boundary assumes trusted in-process code.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes as w
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import sys

from .contracts import MemoryContractError, _identifier


_NAMESPACE_DOMAIN = b"nayeon.personal.memory.windows-owner.v1\x00"
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_TYPE = 8
_TOKEN_PRIMARY = 1
_ERROR_NO_TOKEN = 1008
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x0800
# Process and thread pseudo-handles, plus the three token pseudo-handles.
_PSEUDO_HANDLES = frozenset(w.HANDLE(value).value for value in (-1, -2, -4, -5, -6))
_SID_HEADER_BYTES = 8
_MAX_SID_SUBAUTHORITIES = 15
_ANONYMOUS_LOGON_SID = b"\x01\x01\x00\x00\x00\x00\x00\x05\x07\x00\x00\x00"
_NATIVE_ERRORS = (OSError, ctypes.ArgumentError, ValueError, TypeError, OverflowError)


class WindowsMemoryOwnerStatus(str, Enum):
    RESOLVED = "resolved"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    UNAVAILABLE = "unavailable"
    IMPERSONATED = "impersonated"
    WRONG_TOKEN_TYPE = "wrong_token_type"
    MALFORMED_IDENTITY = "malformed_identity"
    NATIVE_FAILURE = "native_failure"
    CLEANUP_FAILED = "cleanup_failed"


@dataclass(frozen=True, slots=True)
class WindowsMemoryOwnerResultV1:
    status: WindowsMemoryOwnerStatus
    owner_namespace: str | None = field(default=None, repr=False)


class _Refusal(Exception):
    def __init__(self, status: WindowsMemoryOwnerStatus) -> None:
        self.status = status


class _TokenUser(ctypes.Structure):
    # TOKEN_USER contains one SID_AND_ATTRIBUTES.
    _fields_ = [("sid", w.LPVOID), ("attributes", w.DWORD)]


class _TokenUserBuffer(ctypes.Structure):
    _fields_ = [
        ("user", _TokenUser),
        ("sid_space", ctypes.c_ubyte * (_SID_HEADER_BYTES + 4 * _MAX_SID_SUBAUTHORITIES)),
    ]


class _WindowsTokenApi:
    """Lazy Win32 bindings with query-only token access."""

    def __init__(self) -> None:
        kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True,
                               winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
        security = ctypes.WinDLL("advapi32.dll", use_last_error=True,
                                 winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)

        def bind(dll, name, result, *args):
            function = getattr(dll, name)
            function.restype = result
            function.argtypes = args
            return function

        handle_out = ctypes.POINTER(w.HANDLE)
        self.current_process = bind(kernel, "GetCurrentProcess", w.HANDLE)
        self.current_thread = bind(kernel, "GetCurrentThread", w.HANDLE)
        self.close_handle = bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self.open_process_token = bind(security, "OpenProcessToken", w.BOOL,
                                       w.HANDLE, w.DWORD, handle_out)
        self.open_thread_token = bind(security, "OpenThreadToken", w.BOOL,
                                      w.HANDLE, w.DWORD, w.BOOL, handle_out)
        self.token_information = bind(security, "GetTokenInformation", w.BOOL,
                                      w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD,
                                      ctypes.POINTER(w.DWORD))
        self.is_valid_sid = bind(security, "IsValidSid", w.BOOL, w.LPVOID)
        self.get_last_error = ctypes.get_last_error
        self.set_last_error = ctypes.set_last_error


def _close_token(api: _WindowsTokenApi, token: w.HANDLE) -> None:
    try:
        if api.close_handle(token):
            return
    except _NATIVE_ERRORS:
        pass
    # Handle ownership is uncertain. Retrying a close could hit a reused handle.
    raise _Refusal(WindowsMemoryOwnerStatus.CLEANUP_FAILED)


def _require_open_handle(token: w.HANDLE) -> None:
    if token.value is None or token.value in _PSEUDO_HANDLES:
        raise _Refusal(WindowsMemoryOwnerStatus.NATIVE_FAILURE)


def _require_unimpersonated_thread(api: _WindowsTokenApi) -> None:
    thread = api.current_thread()
    if not thread:
        raise _Refusal(WindowsMemoryOwnerStatus.NATIVE_FAILURE)
    token = w.HANDLE()
    api.set_last_error(0)
    if api.open_thread_token(thread, _TOKEN_QUERY, True, ctypes.byref(token)):
        _require_open_handle(token)
        _close_token(api, token)
        raise _Refusal(WindowsMemoryOwnerStatus.IMPERSONATED)
    # Access denied and anonymous impersonation are ambiguous. Only a freshly
    # reported ERROR_NO_TOKEN establishes the absence of a thread token.
    if api.get_last_error() != _ERROR_NO_TOKEN:
        raise _Refusal(WindowsMemoryOwnerStatus.NATIVE_FAILURE)


def _namespace_from_process_token(api: _WindowsTokenApi, token: w.HANDLE) -> str:
    token_type = ctypes.c_int()
    returned = w.DWORD()
    if (not api.token_information(token, _TOKEN_TYPE, ctypes.byref(token_type),
                                  ctypes.sizeof(token_type), ctypes.byref(returned))
            or returned.value != ctypes.sizeof(token_type)):
        raise _Refusal(WindowsMemoryOwnerStatus.NATIVE_FAILURE)
    if token_type.value != _TOKEN_PRIMARY:
        raise _Refusal(WindowsMemoryOwnerStatus.WRONG_TOKEN_TYPE)

    buffer = _TokenUserBuffer()
    capacity = ctypes.sizeof(buffer)
    returned.value = 0
    try:
        if not api.token_information(token, _TOKEN_USER, ctypes.byref(buffer),
                                     capacity, ctypes.byref(returned)):
            raise _Refusal(WindowsMemoryOwnerStatus.NATIVE_FAILURE)

        pointer = buffer.user.sid or 0
        offset = pointer - ctypes.addressof(buffer)
        if (returned.value > capacity or offset < ctypes.sizeof(_TokenUser)
                or offset % 4 or offset + _SID_HEADER_BYTES > returned.value):
            raise _Refusal(WindowsMemoryOwnerStatus.MALFORMED_IDENTITY)
        data = memoryview(buffer).cast("B")
        count = data[offset + 1]
        end = offset + _SID_HEADER_BYTES + 4 * count
        if (data[offset] != 1 or not 1 <= count <= _MAX_SID_SUBAUTHORITIES
                or end > returned.value):
            raise _Refusal(WindowsMemoryOwnerStatus.MALFORMED_IDENTITY)
        sid = data[offset:end]
        if (not any(sid[2:_SID_HEADER_BYTES]) or sid == _ANONYMOUS_LOGON_SID
                or not api.is_valid_sid(pointer)):
            raise _Refusal(WindowsMemoryOwnerStatus.MALFORMED_IDENTITY)

        # Hash the canonical binary SID, excluding attributes and native padding.
        digest = hashlib.sha256(_NAMESPACE_DOMAIN)
        digest.update(sid)
        namespace = digest.digest()[:16].hex()
        _identifier(namespace)
        return namespace
    finally:
        ctypes.memset(ctypes.addressof(buffer), 0, capacity)


def _resolve_owner(api: _WindowsTokenApi) -> WindowsMemoryOwnerResultV1:
    """Private test seam. Production supplies only the fixed Win32 adapter."""
    try:
        _require_unimpersonated_thread(api)
        process = api.current_process()
        token = w.HANDLE()
        if not process or not api.open_process_token(process, _TOKEN_QUERY, ctypes.byref(token)):
            raise _Refusal(WindowsMemoryOwnerStatus.NATIVE_FAILURE)
        _require_open_handle(token)
        try:
            namespace = _namespace_from_process_token(api, token)
        finally:
            _close_token(api, token)
        _require_unimpersonated_thread(api)
        return WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.RESOLVED, namespace)
    except _Refusal as refusal:
        return WindowsMemoryOwnerResultV1(refusal.status)
    except MemoryContractError:
        return WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.MALFORMED_IDENTITY)
    except _NATIVE_ERRORS:
        return WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.NATIVE_FAILURE)


def resolve_current_windows_memory_owner_v1() -> WindowsMemoryOwnerResultV1:
    """Read the primary token of this process on the calling Windows thread."""
    if sys.platform != "win32":
        return WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.UNSUPPORTED_PLATFORM)
    try:
        api = _WindowsTokenApi()
    except (AttributeError, *_NATIVE_ERRORS):
        return WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.UNAVAILABLE)
    return _resolve_owner(api)
