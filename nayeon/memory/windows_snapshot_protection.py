"""Trusted-host, current-user DPAPI protection for canonical Memory snapshots.

The envelope uses Windows user-scoped protection for confidentiality and
integrity. Rollback protection, human consent, filesystem custody and
protection from arbitrary same-user process code are outside this boundary.
DPAPI and the primary token resolver are trusted, and Windows recovery
semantics apply. Wiping covers owned mutable buffers where possible.
Immutable Python values and platform-managed copies may remain in memory.

All integers in the V1 format are little-endian. The envelope is eight magic
bytes, one version byte, a uint32 ciphertext length, the DPAPI blob, and a
32-byte HMAC-SHA256 tag. The DPAPI plaintext is the domain/version/owner
binding, a uint32 JSON length, a fresh 32-byte MAC key, and canonical V1 JSON.
The binding is also DPAPI optional entropy. The tag covers the full outer
header, ciphertext and JSON, in that order.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
from enum import Enum
import hmac
from os import urandom
import struct
import sys

from .contracts import MemoryContractError, _identifier
from .snapshot_codec import (
    MAX_SNAPSHOT_JSON_BYTES,
    memory_snapshot_to_json_v1,
    parse_memory_snapshot_json_v1,
)
from .storage_snapshot import MemoryStorageSnapshotV1
from .windows_owner_identity import (
    WindowsMemoryOwnerResultV1,
    WindowsMemoryOwnerStatus,
    resolve_current_windows_memory_owner_v1,
)


_MAGIC = b"NYMEMDP\x00"
_VERSION = 1
_BINDING_DOMAIN = b"nayeon.personal.memory.snapshot.dpapi\x00" + bytes([_VERSION])
_OWNER_BYTES = 16
_OUTER_HEADER = struct.Struct("<8sBI")
_JSON_LENGTH = struct.Struct("<I")
_MAC_KEY_BYTES = 32
_TAG_BYTES = 32
_CLEAR_HEADER_BYTES = len(_BINDING_DOMAIN) + _OWNER_BYTES + _JSON_LENGTH.size + _MAC_KEY_BYTES
_MAX_CLEAR_BYTES = _CLEAR_HEADER_BYTES + MAX_SNAPSHOT_JSON_BYTES
_MAX_PROTECTED_BYTES = _MAX_CLEAR_BYTES + 4096  # Bounded allowance for DPAPI overhead.

_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x0800
_CLASSIC_DPAPI_HEADER = struct.Struct("<I16sI16sI")
_CLASSIC_DPAPI_PROVIDER = bytes.fromhex("d08c9ddf0115d1118c7a00c04fc297eb")
_MIN_PROTECTED_BYTES = _CLASSIC_DPAPI_HEADER.size + 1
_ENVELOPE_OVERHEAD = _OUTER_HEADER.size + _TAG_BYTES
MAX_WINDOWS_SNAPSHOT_ENVELOPE_BYTES = _ENVELOPE_OVERHEAD + _MAX_PROTECTED_BYTES
_NATIVE_ERRORS = (OSError, ctypes.ArgumentError, ValueError, TypeError, OverflowError, MemoryError)


class WindowsSnapshotProtectionStatus(str, Enum):
    OK = "ok"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    UNAVAILABLE = "unavailable"
    OWNER_REJECTED = "owner_rejected"
    INVALID_SNAPSHOT = "invalid_snapshot"
    INVALID_ENVELOPE = "invalid_envelope"
    NATIVE_FAILURE = "native_failure"
    CLEANUP_FAILED = "cleanup_failed"


@dataclass(frozen=True, slots=True)
class WindowsSnapshotProtectResultV1:
    status: WindowsSnapshotProtectionStatus
    envelope: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class WindowsSnapshotUnprotectResultV1:
    status: WindowsSnapshotProtectionStatus
    snapshot: MemoryStorageSnapshotV1 | None = field(default=None, repr=False)


class _Refusal(Exception):
    def __init__(self, status: WindowsSnapshotProtectionStatus) -> None:
        self.status = status


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


class _WindowsDpapi:
    """The only production adapter. Tests replace this private constructor."""

    def __init__(self) -> None:
        crypt = ctypes.WinDLL("crypt32.dll", use_last_error=True,
                              winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
        kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True,
                                winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)

        def bind(dll, name, result, *args):
            function = getattr(dll, name)
            function.restype = result
            function.argtypes = args
            return function

        blob = ctypes.POINTER(_DataBlob)
        pointer = ctypes.c_void_p
        self.protect = bind(crypt, "CryptProtectData", ctypes.c_int32,
                            blob, ctypes.c_wchar_p, blob, pointer, pointer, ctypes.c_uint32, blob)
        self.unprotect = bind(crypt, "CryptUnprotectData", ctypes.c_int32,
                              blob, ctypes.POINTER(pointer), blob, pointer, pointer,
                              ctypes.c_uint32, blob)
        self.local_size = bind(kernel, "LocalSize", ctypes.c_size_t, pointer)
        self.local_free = bind(kernel, "LocalFree", pointer, pointer)


def _load_dpapi() -> _WindowsDpapi:
    try:
        return _WindowsDpapi()
    except (AttributeError, *_NATIVE_ERRORS):
        raise _Refusal(WindowsSnapshotProtectionStatus.UNAVAILABLE) from None


def _current_owner() -> str:
    result = resolve_current_windows_memory_owner_v1()
    if (type(result) is not WindowsMemoryOwnerResultV1
            or result.status is not WindowsMemoryOwnerStatus.RESOLVED):
        raise _Refusal(WindowsSnapshotProtectionStatus.OWNER_REJECTED)
    try:
        _identifier(result.owner_namespace)
    except MemoryContractError:
        raise _Refusal(WindowsSnapshotProtectionStatus.OWNER_REJECTED) from None
    return result.owner_namespace


def _require_same_owner(owner: str) -> None:
    if _current_owner() != owner:
        raise _Refusal(WindowsSnapshotProtectionStatus.OWNER_REJECTED)


def _binding(owner: str) -> bytes:
    return _BINDING_DOMAIN + bytes.fromhex(owner)


def _is_user_dpapi_blob(blob: bytes | bytearray | memoryview) -> bool:
    if not _MIN_PROTECTED_BYTES <= len(blob) <= _MAX_PROTECTED_BYTES:
        return False
    version, provider, key_version, key_id, flags = _CLASSIC_DPAPI_HEADER.unpack_from(blob)
    # CryptUnprotectData accepts either scope. Admit only the classic V1 Windows
    # user-scope header. This is a conservative layout check, followed by native
    # cryptographic verification. Unknown providers, layouts, and flags fail closed.
    return (version == key_version == 1 and provider == _CLASSIC_DPAPI_PROVIDER
            and any(key_id) and flags in (0, _CRYPTPROTECT_UI_FORBIDDEN))


def _buffer(data: bytearray):
    return (ctypes.c_ubyte * len(data)).from_buffer(data)


def _wipe(data: bytearray) -> None:
    ctypes.memset(_buffer(data), 0, len(data))


def _release_output(api: _WindowsDpapi, pointer: int, wipe_size: int) -> None:
    try:
        try:
            if wipe_size:
                ctypes.memset(pointer, 0, wipe_size)
        finally:
            if api.local_free(pointer):
                raise _Refusal(WindowsSnapshotProtectionStatus.CLEANUP_FAILED)
    except _NATIVE_ERRORS:
        raise _Refusal(WindowsSnapshotProtectionStatus.CLEANUP_FAILED) from None


def _dpapi(api: _WindowsDpapi, *, encrypt: bool, source: bytearray,
           binding: bytes, owner: str) -> bytearray:
    if encrypt:
        operation = api.protect
        min_size, max_size = _MIN_PROTECTED_BYTES, _MAX_PROTECTED_BYTES
    else:
        operation = api.unprotect
        min_size, max_size = _CLEAR_HEADER_BYTES + 1, _MAX_CLEAR_BYTES
    input_buffer = _buffer(source)
    entropy_buffer = (ctypes.c_ubyte * len(binding)).from_buffer_copy(binding)
    source_blob = _DataBlob(len(source), ctypes.addressof(input_buffer))
    entropy_blob = _DataBlob(len(binding), ctypes.addressof(entropy_buffer))
    output = _DataBlob()
    capacity = 0
    copied = None
    try:
        try:
            _require_same_owner(owner)
            try:
                ok = operation(ctypes.byref(source_blob), None, ctypes.byref(entropy_blob),
                               None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output))
            finally:
                if output.data:
                    capacity = api.local_size(output.data)
            if not ok or not output.data or not min_size <= output.size <= min(capacity, max_size):
                raise _Refusal(WindowsSnapshotProtectionStatus.NATIVE_FAILURE)
            copied = bytearray(output.size)
            ctypes.memmove(_buffer(copied), output.data, output.size)
        finally:
            if output.data:
                # LocalSize establishes a safe write bound even on a failed call
                # or an invalid cbData. Free once even if sizing or wiping fails.
                _release_output(api, output.data, min(capacity, max_size))
    except BaseException:
        if copied is not None:
            _wipe(copied)
        raise
    return copied


def _tag(key: bytearray, signed_envelope: bytes | memoryview,
         canonical_json: bytes | memoryview) -> bytes:
    # DPAPI can report success with corrupted data. Authenticate both the exact
    # received wire image and the recovered JSON before parsing it.
    mac = hmac.new(key, digestmod="sha256")
    mac.update(signed_envelope)
    mac.update(canonical_json)
    return mac.digest()


def protect_windows_memory_snapshot_v1(snapshot: MemoryStorageSnapshotV1) -> WindowsSnapshotProtectResultV1:
    """Protect an exact snapshot for the freshly resolved calling Windows user."""
    if sys.platform != "win32":
        return WindowsSnapshotProtectResultV1(WindowsSnapshotProtectionStatus.UNSUPPORTED_PLATFORM)
    if type(snapshot) is not MemoryStorageSnapshotV1:
        return WindowsSnapshotProtectResultV1(WindowsSnapshotProtectionStatus.INVALID_SNAPSHOT)
    try:
        owner = _current_owner()
        canonical_json = memory_snapshot_to_json_v1(snapshot, owner_namespace=owner)
        if not 1 <= len(canonical_json) <= MAX_SNAPSHOT_JSON_BYTES:
            raise _Refusal(WindowsSnapshotProtectionStatus.INVALID_SNAPSHOT)
        api = _load_dpapi()
        binding = _binding(owner)
        key = bytearray(urandom(_MAC_KEY_BYTES))
        try:
            clear = bytearray(_CLEAR_HEADER_BYTES + len(canonical_json))
            try:
                clear[:len(binding)] = binding
                _JSON_LENGTH.pack_into(clear, len(binding), len(canonical_json))
                key_start = len(binding) + _JSON_LENGTH.size
                clear[key_start:_CLEAR_HEADER_BYTES] = key
                clear[_CLEAR_HEADER_BYTES:] = canonical_json
                protected = _dpapi(api, encrypt=True, source=clear, binding=binding, owner=owner)
            finally:
                _wipe(clear)
            if not _is_user_dpapi_blob(protected):
                raise _Refusal(WindowsSnapshotProtectionStatus.NATIVE_FAILURE)
            signed = _OUTER_HEADER.pack(_MAGIC, _VERSION, len(protected)) + bytes(protected)
            envelope = signed + _tag(key, signed, canonical_json)
        finally:
            _wipe(key)
        _require_same_owner(owner)
        return WindowsSnapshotProtectResultV1(WindowsSnapshotProtectionStatus.OK, envelope)
    except _Refusal as refusal:
        return WindowsSnapshotProtectResultV1(refusal.status)
    except MemoryContractError:
        return WindowsSnapshotProtectResultV1(WindowsSnapshotProtectionStatus.INVALID_SNAPSHOT)
    except _NATIVE_ERRORS:
        return WindowsSnapshotProtectResultV1(WindowsSnapshotProtectionStatus.NATIVE_FAILURE)


def unprotect_windows_memory_snapshot_v1(envelope: bytes) -> WindowsSnapshotUnprotectResultV1:
    """Verify a V1 envelope and return a canonical snapshot for the calling user."""
    if sys.platform != "win32":
        return WindowsSnapshotUnprotectResultV1(WindowsSnapshotProtectionStatus.UNSUPPORTED_PLATFORM)
    invalid = WindowsSnapshotProtectionStatus.INVALID_ENVELOPE
    if (type(envelope) is not bytes
            or not _ENVELOPE_OVERHEAD + _MIN_PROTECTED_BYTES
            <= len(envelope) <= MAX_WINDOWS_SNAPSHOT_ENVELOPE_BYTES):
        return WindowsSnapshotUnprotectResultV1(invalid)
    magic, version, length = _OUTER_HEADER.unpack_from(envelope)
    if magic != _MAGIC or version != _VERSION or length != len(envelope) - _ENVELOPE_OVERHEAD:
        return WindowsSnapshotUnprotectResultV1(invalid)
    signed = memoryview(envelope)[:-_TAG_BYTES]
    protected = signed[_OUTER_HEADER.size:]
    if not _is_user_dpapi_blob(protected):
        return WindowsSnapshotUnprotectResultV1(invalid)
    try:
        owner = _current_owner()
        api = _load_dpapi()
        binding = _binding(owner)
        clear = _dpapi(api, encrypt=False, source=bytearray(protected), binding=binding, owner=owner)
        try:
            if not clear.startswith(binding):
                raise _Refusal(invalid)
            (json_size,) = _JSON_LENGTH.unpack_from(clear, len(binding))
            if (not 1 <= json_size <= MAX_SNAPSHOT_JSON_BYTES
                    or json_size != len(clear) - _CLEAR_HEADER_BYTES):
                raise _Refusal(invalid)
            canonical_json = memoryview(clear)[_CLEAR_HEADER_BYTES:]
            key = clear[len(binding) + _JSON_LENGTH.size:_CLEAR_HEADER_BYTES]
            try:
                if not hmac.compare_digest(_tag(key, signed, canonical_json), envelope[-_TAG_BYTES:]):
                    raise _Refusal(invalid)
            finally:
                _wipe(key)
            snapshot = parse_memory_snapshot_json_v1(bytes(canonical_json), owner_namespace=owner)
        finally:
            _wipe(clear)
        _require_same_owner(owner)
        return WindowsSnapshotUnprotectResultV1(WindowsSnapshotProtectionStatus.OK, snapshot)
    except _Refusal as refusal:
        return WindowsSnapshotUnprotectResultV1(refusal.status)
    except MemoryContractError:
        return WindowsSnapshotUnprotectResultV1(invalid)
    except _NATIVE_ERRORS:
        return WindowsSnapshotUnprotectResultV1(WindowsSnapshotProtectionStatus.NATIVE_FAILURE)
