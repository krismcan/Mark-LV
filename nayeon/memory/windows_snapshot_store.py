"""Inactive, local NTFS custody for the current account's DPAPI snapshot.

Load is read-only. First publication uses a handle-relative, no-overwrite
rename. Updates publish to the other of two fixed names by the same no-replace
operation. The prior snapshot denies write and delete sharing until a checked
successor has been published. Only then is the prior retired by its own handle.
If interrupted, two files can coexist. The successor names the prior revision
in a checksummed store header, which is separate from the DPAPI envelope.
A trusted host must enforce policy and confirmation. The account, SYSTEM, and
administrators are trusted by the filesystem policy. Arbitrary same-user code
can bypass the guard, change ACLs or replace files. Revisions detect stale
writes against the current file. They do not detect rollback of an older file.
File flush and verified publication do not establish power-loss durability.
An interruption may leave an empty or encrypted staging file. No scavenging runs.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes as w
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import re
import sys
from uuid import uuid4

from .storage_snapshot import MemoryStorageSnapshotV1
from .windows_owner_identity import (
    _NAMESPACE_DOMAIN,
    _TOKEN_QUERY,
    _TOKEN_USER,
    _TokenUser,
    _TokenUserBuffer,
    _WindowsTokenApi,
    _close_token,
    _namespace_from_process_token,
    _require_open_handle,
    _require_unimpersonated_thread,
    _Refusal as _OwnerRefusal,
)
from .windows_snapshot_protection import (
    MAX_WINDOWS_SNAPSHOT_ENVELOPE_BYTES,
    WindowsSnapshotProtectionStatus,
    WindowsSnapshotProtectResultV1,
    WindowsSnapshotUnprotectResultV1,
    protect_windows_memory_snapshot_v1,
    unprotect_windows_memory_snapshot_v1,
)


_DIRECTORY = "Nayeon.Memory.V1"
_LEAF = "snapshot.dpapi"
_ALTERNATE = "snapshot-next.dpapi"
_SLOTS = (_LEAF, _ALTERNATE)
_WRITER = ".snapshot-writer.lock"
_LIMIT = MAX_WINDOWS_SNAPSHOT_ENVELOPE_BYTES
_SLOT_MAGIC = b"NYMEMSL\x01"
_SLOT_PREFIX = len(_SLOT_MAGIC) + 32
_SLOT_HEADER = _SLOT_PREFIX + 32
_SLOT_LIMIT = _LIMIT + _SLOT_HEADER
_DLL_ERRORS = (AttributeError, OSError, ctypes.ArgumentError, ValueError,
               TypeError, OverflowError, MemoryError, _OwnerRefusal)
_SYSTEM = "S-1-5-18"
_ADMINS = "S-1-5-32-544"
_TRUSTED_OWNERS = frozenset({
    _SYSTEM, _ADMINS, "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
})
_ALL_FILE_ACCESS = 0x1F01FF
_ANCESTOR_MUTATION = 0xD0000 | 0x40 | 0x110 | 0x52000000
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_NAME_NOT_FOUND = 0xC0000034
_NAME_COLLISION = 0xC0000035
_SHARING_VIOLATION = 0xC0000043
_UNSUPPORTED_RENAME = frozenset({0xC0000002, 0xC0000003, 0xC00000BB})


class WindowsSnapshotStoreStatus(str, Enum):
    OK = "ok"
    MISSING = "missing"
    CORRUPT = "corrupt"
    REFUSED = "refused"
    BUSY = "busy"
    CONFLICT = "conflict"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class WindowsSnapshotLoadResultV1:
    status: WindowsSnapshotStoreStatus
    snapshot: MemoryStorageSnapshotV1 | None = field(default=None, repr=False)
    revision: str | None = field(default=None, repr=False, compare=False)


class _Refused(Exception):
    def __init__(self, status: WindowsSnapshotStoreStatus = WindowsSnapshotStoreStatus.REFUSED):
        self.status = status


class _PublicationRejected(_Refused):
    """The native operation definitively declined the rename."""


@dataclass(slots=True)
class _Publication:
    # Until independent readback and release succeed, the slot may have changed.
    entered: bool = False


@dataclass(frozen=True, slots=True)
class _Identity:
    sid: bytes = field(repr=False)
    namespace: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Evidence:
    volume: int
    file_id: bytes
    size: int


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", w.WORD), ("maximum", w.WORD), ("buffer", ctypes.c_void_p)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [("length", w.DWORD), ("root", w.HANDLE),
                ("name", ctypes.POINTER(_UnicodeString)), ("flags", w.DWORD),
                ("descriptor", ctypes.c_void_p), ("quality_of_service", ctypes.c_void_p)]


class _IoStatus(ctypes.Structure):
    # The first slot is the native NTSTATUS/pointer union.
    _fields_ = [("result", ctypes.c_void_p), ("information", ctypes.c_size_t)]


class _RenameInformation(ctypes.Structure):
    # Legacy FileRenameInformation interprets the first byte as ReplaceIfExists.
    _fields_ = [("flags", w.DWORD), ("root", w.HANDLE), ("name_length", w.DWORD),
                ("name", w.WCHAR * 1)]


class _FileInfo(ctypes.Structure):
    _fields_ = [("attributes", w.DWORD), ("created", w.FILETIME), ("accessed", w.FILETIME),
                ("written", w.FILETIME), ("serial", w.DWORD), ("size_high", w.DWORD),
                ("size_low", w.DWORD), ("links", w.DWORD), ("index_high", w.DWORD),
                ("index_low", w.DWORD)]


class _TagInfo(ctypes.Structure):
    _fields_ = [("attributes", w.DWORD), ("tag", w.DWORD)]


class _FileId(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_uint64), ("identifier", ctypes.c_ubyte * 16)]


class _Guid(ctypes.Structure):
    _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", w.BYTE * 8)]


class _Acl(ctypes.Structure):
    _fields_ = [("revision", w.BYTE), ("reserved", w.BYTE), ("size", w.WORD),
                ("count", w.WORD), ("reserved2", w.WORD)]


def _sid_text(sid: bytes) -> str:
    if not 12 <= len(sid) <= 68 or sid[0] != 1 or len(sid) != 8 + 4 * sid[1]:
        raise _Refused()
    authority = int.from_bytes(sid[2:8], "big")
    subauthorities = [str(int.from_bytes(sid[i:i + 4], "little"))
                      for i in range(8, len(sid), 4)]
    return "-".join(("S", "1", str(authority), *subauthorities))


def _profile_parts(path: str) -> tuple[str, ...]:
    # Inspect the original spelling before any path library can normalize it.
    if type(path) is not str or not re.match(r"\A[A-Za-z]:\\", path) or len(path) > 240:
        raise _Refused()
    parts = path[3:].split("\\")
    if len(parts) < 2:
        raise _Refused()
    for part in parts:
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if (not part or part[-1:] in (".", " ")
                or any(ord(char) < 32 or char in '<>:"/|?*' for char in part)
                or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", stem)):
            raise _Refused()
    return (path[0].upper() + ":\\", *parts)


def _capture_identity(api: _WindowsTokenApi) -> _Identity:
    _require_unimpersonated_thread(api)
    process = api.current_process()
    token = w.HANDLE()
    buffer = _TokenUserBuffer()
    if not process or not api.open_process_token(process, _TOKEN_QUERY, ctypes.byref(token)):
        raise _Refused()
    _require_open_handle(token)
    try:
        # Reuse the existing primary-token and SID validation, on the very token
        # from which we obtain the exact SID for filesystem ACL comparisons.
        namespace = _namespace_from_process_token(api, token)
        length = w.DWORD()
        capacity = ctypes.sizeof(buffer)
        base = ctypes.addressof(buffer)
        if not api.token_information(token, _TOKEN_USER, ctypes.byref(buffer), capacity,
                                     ctypes.byref(length)):
            raise _Refused()
        offset = (buffer.user.sid or 0) - base
        if (offset < ctypes.sizeof(_TokenUser) or offset % 4
                or not offset + 8 <= length.value <= capacity):
            raise _Refused()
        raw = memoryview(buffer).cast("B")
        end = offset + 8 + 4 * raw[offset + 1]
        if end > length.value:
            raise _Refused()
        sid = bytes(raw[offset:end])
        if (_sid_text(sid) in {_SYSTEM, _ADMINS} or not api.is_valid_sid(buffer.user.sid)
                or hashlib.sha256(_NAMESPACE_DOMAIN + sid).digest()[:16].hex() != namespace):
            raise _Refused()
    finally:
        ctypes.memset(ctypes.addressof(buffer), 0, ctypes.sizeof(buffer))
        _close_token(api, token)
    _require_unimpersonated_thread(api)
    return _Identity(sid, namespace)


class _WindowsNative:
    """Lazy Win32/NT adapter. Only the drive root is opened by absolute name."""

    def __init__(self) -> None:
        kernel, security, shell, ole, nt = (
            ctypes.WinDLL(name + ".dll", use_last_error=True, winmode=0x0800)
            for name in ("kernel32", "advapi32", "shell32", "ole32", "ntdll")
        )
        ptr = ctypes.c_void_p
        out = ctypes.POINTER(ptr)
        dword = ctypes.POINTER(w.DWORD)

        def bind(dll, name, result, *args):
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = result, args
            return fn

        self._tokens = _WindowsTokenApi()
        self._known_folder = bind(shell, "SHGetKnownFolderPath", w.LONG,
                                  ctypes.POINTER(_Guid), w.DWORD, w.HANDLE, out)
        self._free_folder = bind(ole, "CoTaskMemFree", None, ptr)
        self._drive_type = bind(kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)
        self._volume = bind(kernel, "GetVolumeInformationByHandleW", w.BOOL, w.HANDLE,
                            w.LPWSTR, w.DWORD, dword, dword, dword, w.LPWSTR, w.DWORD)
        self._open_root = bind(kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD,
                               w.DWORD, ptr, w.DWORD, w.DWORD, w.HANDLE)
        self._open = bind(nt, "NtCreateFile", w.LONG, out, w.DWORD,
                          ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatus), ptr,
                          w.DWORD, w.DWORD, w.DWORD, w.DWORD, ptr, w.DWORD)
        self._set = bind(nt, "NtSetInformationFile", w.LONG, w.HANDLE,
                         ctypes.POINTER(_IoStatus), ptr, w.DWORD, ctypes.c_int)
        self._close = bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self._type = bind(kernel, "GetFileType", w.DWORD, w.HANDLE)
        self._info = bind(kernel, "GetFileInformationByHandle", w.BOOL, w.HANDLE,
                          ctypes.POINTER(_FileInfo))
        self._info_ex = bind(kernel, "GetFileInformationByHandleEx", w.BOOL,
                             w.HANDLE, ctypes.c_int, ptr, w.DWORD)
        self._name = bind(kernel, "GetFinalPathNameByHandleW", w.DWORD,
                          w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD)
        self._read = bind(kernel, "ReadFile", w.BOOL, w.HANDLE, ptr, w.DWORD, dword, ptr)
        self._write = bind(kernel, "WriteFile", w.BOOL, w.HANDLE, ptr, w.DWORD, dword, ptr)
        self._seek = bind(kernel, "SetFilePointerEx", w.BOOL, w.HANDLE, ctypes.c_int64, ptr, w.DWORD)
        self._flush = bind(kernel, "FlushFileBuffers", w.BOOL, w.HANDLE)
        self._security = bind(security, "GetSecurityInfo", w.DWORD,
                              w.HANDLE, ctypes.c_int, w.DWORD, out, out, out, out, out)
        self._control = bind(security, "GetSecurityDescriptorControl", w.BOOL,
                             ptr, ctypes.POINTER(w.WORD), dword)
        self._valid_acl = bind(security, "IsValidAcl", w.BOOL, ptr)
        self._get_ace = bind(security, "GetAce", w.BOOL, ptr, w.DWORD, out)
        self._sid_size = bind(security, "GetLengthSid", w.DWORD, ptr)
        self._sddl = bind(security, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                          w.BOOL, w.LPCWSTR, w.DWORD, out, dword)
        self._free = bind(kernel, "LocalFree", ptr, ptr)

    def identity(self) -> _Identity:
        return _capture_identity(self._tokens)

    def known_folder(self) -> str:
        folder = _Guid(0xF1B32785, 0x6FBA, 0x4FCF,
                       (w.BYTE * 8)(0x9D, 0x55, 0x7B, 0x8E, 0x7F, 0x15, 0x70, 0x91))
        result = ctypes.c_void_p()
        try:
            # KF_FLAG_DONT_VERIFY avoids probing a redirected folder before
            # local-path and drive admission. There is no creation flag or fallback.
            if (self._known_folder(ctypes.byref(folder), 0x4000, None, ctypes.byref(result))
                    or not result.value):
                raise _Refused()
            return ctypes.wstring_at(result)
        finally:
            if result.value:
                self._free_folder(result)

    def close(self, handle: int) -> None:
        if not self._close(handle):
            raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED)

    def open_root(self, root: str) -> int:
        if self._drive_type(root) != 3:  # DRIVE_FIXED
            raise _Refused()
        handle = self._open_root("\\\\?\\" + root, 0x200A0, 3, None, 3, 0x02200000, None)
        if handle in (None, 0, _INVALID_HANDLE):
            raise _Refused()
        return handle

    def require_volume(self, handle: int) -> None:
        filesystem, flags = ctypes.create_unicode_buffer(32), w.DWORD()
        if (not self._volume(handle, None, 0, None, None, ctypes.byref(flags),
                             filesystem, len(filesystem))
                or filesystem.value != "NTFS" or not flags.value & 8):  # persistent ACLs
            raise _Refused()

    @contextmanager
    def _private_descriptor(self, identity: _Identity):
        owner = _sid_text(identity.sid)
        descriptor = ctypes.c_void_p()
        try:
            text = f"O:{owner}D:P(A;;FA;;;{owner})(A;;FA;;;SY)(A;;FA;;;BA)"
            if not self._sddl(text, 1, ctypes.byref(descriptor), None) or not descriptor.value:
                raise _Refused()
            yield descriptor
        finally:
            if descriptor.value and self._free(descriptor):
                raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED)

    def open_child(self, parent: int, name: str, *, directory: bool = False,
                   optional: bool = False, create: _Identity | None = None,
                   verify_publication: bool = False, add_file: bool = False,
                   exclusive: bool = False, delete_access: bool = False,
                   verify_prior: bool = False) -> int | None:
        if delete_access and (name not in _SLOTS or directory or create is not None
                              or exclusive or verify_publication or verify_prior):
            raise _Refused()
        if verify_prior and (name not in _SLOTS or directory or create is not None
                             or exclusive or verify_publication):
            raise _Refused()
        if create is None:
            return self._open_child(parent, name, directory, optional, None,
                                    verify_publication, add_file, exclusive=exclusive,
                                    delete_access=delete_access, verify_prior=verify_prior)
        handle = None
        try:
            with self._private_descriptor(create) as descriptor:
                handle = self._open_child(parent, name, directory, False, descriptor,
                                          False, add_file, exclusive=exclusive)
        except BaseException:
            if handle is not None:
                self.close(handle)
            raise
        return handle

    def _open_child(self, parent, name, directory, optional, descriptor, verify_publication,
                    add_file, *, exclusive=False, delete_access=False, verify_prior=False):
        raw_name = name.encode("utf-16-le")
        if not raw_name or len(raw_name) > 510 or any(c in name for c in "\\/:\x00"):
            raise _Refused()
        buffer = ctypes.create_string_buffer(raw_name + b"\x00\x00")
        unicode = _UnicodeString(len(raw_name), len(raw_name) + 2, ctypes.addressof(buffer))
        # OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE; keep the parent handle as
        # RootDirectory throughout admission, file creation and publication.
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                                       ctypes.pointer(unicode), 0x1040, descriptor, None)
        handle, io = w.HANDLE(), _IoStatus()
        # Directory traverse and attributes, or a synchronous GENERIC_READ file.
        access = 0x120000 | (0xA0 if directory else 0x80000000)
        if add_file:
            access |= 2  # FILE_ADD_FILE on the private storage directory
        share = 3 if directory else 1  # no DELETE; ordinary reads also deny WRITE
        if descriptor and not directory and not exclusive:
            access |= 0x40010000  # GENERIC_WRITE | DELETE, for owned staging only
        if delete_access:
            access |= 0x10000
        if exclusive:
            if name != _WRITER or directory or verify_publication:
                raise _Refused()
            share = 0  # exclusive read of the fixed, empty writer guard
        if verify_prior:
            share = 5  # reciprocate the prior's DELETE access without sharing WRITE
        if verify_publication:
            # Reciprocate the staging handle's WRITE and DELETE access.
            share = 7
        options = 0x200020 | (1 if directory else 0x40)  # no-follow, synchronous, typed
        status = self._open(ctypes.byref(handle), access, ctypes.byref(attributes),
                            ctypes.byref(io), None, 0 if directory else 0x80, share,
                            2 if descriptor else 1, options, None, 0) & 0xFFFFFFFF
        if status == 0:
            if handle.value in (None, 0, _INVALID_HANDLE):
                raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED)
            if io.information != (2 if descriptor else 1):  # FILE_CREATED / FILE_OPENED
                self.close(handle.value)
                raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED)
            return handle.value
        if status == _NAME_NOT_FOUND and optional:
            return None
        if status == _NAME_COLLISION:
            raise _Refused(WindowsSnapshotStoreStatus.CONFLICT)
        if status == _SHARING_VIOLATION:
            raise _Refused(WindowsSnapshotStoreStatus.BUSY)
        raise _Refused()

    def _check_security(self, handle: int, identity: _Identity, policy: str) -> None:
        owner, dacl, descriptor = (ctypes.c_void_p() for _ in range(3))
        control, revision = w.WORD(), w.DWORD()
        try:
            if (self._security(handle, 1, 5, ctypes.byref(owner), None, ctypes.byref(dacl),
                               None, ctypes.byref(descriptor))
                    or not descriptor.value or not owner.value or not dacl.value
                    or not self._valid_acl(dacl)
                    or not self._control(descriptor, ctypes.byref(control), ctypes.byref(revision))
                    or not control.value & 4):  # SE_DACL_PRESENT
                raise _Refused()
            if not self._tokens.is_valid_sid(owner):
                raise _Refused()
            size = self._sid_size(owner)
            if not 12 <= size <= 68:
                raise _Refused()
            owner_sid = ctypes.string_at(owner, size)
            user = _sid_text(identity.sid)
            private = policy == "private"
            if policy == "ancestor":
                if _sid_text(owner_sid) not in _TRUSTED_OWNERS | {user}:
                    raise _Refused()
            elif owner_sid != identity.sid or (private and not control.value & 0x1000):
                raise _Refused()
            allowed = {_SYSTEM, _ADMINS, user}
            trusted = allowed if policy != "ancestor" else _TRUSTED_OWNERS | {user}
            acl = ctypes.cast(dacl, ctypes.POINTER(_Acl)).contents
            if not 1 <= acl.count <= 256 or acl.size < ctypes.sizeof(_Acl):
                raise _Refused()
            seen = set()
            for index in range(acl.count):
                ace = ctypes.c_void_p()
                if not self._get_ace(dacl, index, ctypes.byref(ace)) or not ace.value:
                    raise _Refused()
                start, end = dacl.value + ctypes.sizeof(_Acl), dacl.value + acl.size
                if not start <= ace.value <= end - 8:
                    raise _Refused()
                header = ctypes.string_at(ace, 8)
                kind, flags = header[:2]
                size = int.from_bytes(header[2:4], "little")
                mask = int.from_bytes(header[4:8], "little")
                if kind != 0 or flags & ~0x1F or not 20 <= size <= min(76, end - ace.value):
                    raise _Refused()
                trustee = _sid_text(ctypes.string_at(ace.value + 8, size - 8))
                if private:
                    if flags or trustee not in allowed or trustee in seen or mask != _ALL_FILE_ACCESS:
                        raise _Refused()
                    seen.add(trustee)
                elif trustee not in trusted and not flags & 8:  # not INHERIT_ONLY_ACE
                    mutation = _ANCESTOR_MUTATION | (6 if policy == "profile" else 0)
                    if mask & mutation:
                        raise _Refused()
            if private and seen != allowed:
                raise _Refused()
        finally:
            if descriptor.value and self._free(descriptor):
                raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED)

    def inspect(self, handle: int, path: str, identity: _Identity, *,
                directory: bool = False, policy: str = "private") -> _Evidence:
        info, tag, file_id = _FileInfo(), _TagInfo(), _FileId()
        if (self._type(handle) != 1  # FILE_TYPE_DISK
                or not self._info(handle, ctypes.byref(info))
                or not self._info_ex(handle, 9, ctypes.byref(tag), ctypes.sizeof(tag))
                or not self._info_ex(handle, 18, ctypes.byref(file_id), ctypes.sizeof(file_id))):
            raise _Refused()
        # Reject devices, reparse points and offline/recall-on-access artifacts.
        if ((info.attributes | tag.attributes) & 0x441440 or tag.tag
                or bool(info.attributes & 0x10) != directory
                or bool(tag.attributes & 0x10) != directory
                or (not directory and info.links != 1) or not any(file_id.identifier)):
            raise _Refused()
        if directory:
            flags = w.DWORD()
            # Reject case-sensitive directories and kernels that cannot attest it.
            if not self._info_ex(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags)) or flags.value:
                raise _Refused()
        name = ctypes.create_unicode_buffer(1024)
        size = self._name(handle, name, len(name), 0)  # normalized DOS-volume name
        if not 0 < size < len(name) or name.value != "\\\\?\\" + path:
            raise _Refused()
        self._check_security(handle, identity, policy)
        return _Evidence(file_id.volume, bytes(file_id.identifier),
                         (info.size_high << 32) | info.size_low)

    def read(self, handle: int, limit: int) -> bytes:
        if not self._seek(handle, 0, None, 0):
            raise _Refused()
        data = bytearray()
        while len(data) < limit:
            count = min(65536, limit - len(data))
            buffer, got = ctypes.create_string_buffer(count), w.DWORD()
            if not self._read(handle, buffer, count, ctypes.byref(got), None) or got.value > count:
                raise _Refused()
            if not got.value:
                break
            data.extend(buffer.raw[:got.value])
        return bytes(data)

    def write_and_flush(self, handle: int, envelope: bytes) -> None:
        if type(envelope) is not bytes or not 1 <= len(envelope) <= _SLOT_LIMIT:
            raise _Refused()
        count = w.DWORD()
        if (not self._write(handle, ctypes.c_char_p(envelope), len(envelope), ctypes.byref(count), None)
                or count.value != len(envelope) or not self._flush(handle)):
            raise _Refused()

    def publish_new(self, handle: int, parent: int, name: str = _LEAF) -> None:
        if name not in _SLOTS:
            raise _PublicationRejected()
        encoded = name.encode("utf-16-le")
        offset = _RenameInformation.name.offset
        buffer = ctypes.create_string_buffer(offset + len(encoded))
        rename = _RenameInformation.from_buffer(buffer)
        rename.flags, rename.root, rename.name_length = 0, parent, len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
        io = _IoStatus()
        status = self._set(handle, ctypes.byref(io), buffer, len(buffer), 10) & 0xFFFFFFFF
        if status == 0 and not io.result:
            return
        if status == _NAME_COLLISION:
            raise _PublicationRejected(WindowsSnapshotStoreStatus.CONFLICT)
        if status == _SHARING_VIOLATION:
            raise _PublicationRejected(WindowsSnapshotStoreStatus.BUSY)
        if status in _UNSUPPORTED_RENAME:
            raise _PublicationRejected()
        raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED)

    def mark_for_deletion(self, handle: int) -> None:
        io, disposition = _IoStatus(), w.BYTE(1)
        if self._set(handle, ctypes.byref(io), ctypes.byref(disposition),
                     ctypes.sizeof(disposition), 13) or io.result:
            raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED)


def _same_identity(native: _WindowsNative, identity: _Identity) -> None:
    if native.identity() != identity:
        raise _Refused()


def _inspect_child(native, handle, path, identity, volume, *, directory=False, policy="private"):
    evidence = native.inspect(handle, path, identity, directory=directory, policy=policy)
    if evidence.volume != volume:
        raise _Refused()
    return evidence


def _profile(native, stack, identity):
    anchor, *parts = _profile_parts(native.known_folder())
    _same_identity(native, identity)
    parent = native.open_root(anchor)
    stack.callback(native.close, parent)
    path = anchor
    root = native.inspect(parent, path, identity, directory=True, policy="ancestor")
    native.require_volume(parent)
    for index, part in enumerate(parts):
        path = path.rstrip("\\") + "\\" + part
        parent = native.open_child(parent, part, directory=True)
        stack.callback(native.close, parent)
        policy = "profile" if index == len(parts) - 1 else "ancestor"
        _inspect_child(native, parent, path, identity, root.volume, directory=True, policy=policy)
    return parent, path, root.volume


def _storage(native, stack, identity, *, create, update):
    parent, path, volume = _profile(native, stack, identity)
    path += "\\" + _DIRECTORY
    child = native.open_child(parent, _DIRECTORY, directory=True, optional=True, add_file=create or update)
    if child is None:
        if not create:
            return None, path, volume
        _same_identity(native, identity)
        child = native.open_child(parent, _DIRECTORY, directory=True, create=identity, add_file=True)
    stack.callback(native.close, child)
    _inspect_child(native, child, path, identity, volume, directory=True)
    return child, path, volume


def _writer_guard(native, stack, parent, directory, identity, volume, *, exclusive=True):
    # Readers may share the marker. Only a live exclusive handle admits a writer.
    _same_identity(native, identity)
    handle = native.open_child(parent, _WRITER, optional=True, exclusive=exclusive)
    if handle is None and exclusive:
        try:
            handle = native.open_child(parent, _WRITER, create=identity, exclusive=True)
        except _Refused as error:
            if error.status is not WindowsSnapshotStoreStatus.CONFLICT:
                raise
            handle = native.open_child(parent, _WRITER, exclusive=True)
    if handle is None:
        return None
    stack.callback(native.close, handle)
    path = directory + "\\" + _WRITER
    if _inspect_child(native, handle, path, identity, volume).size != 0:
        raise _Refused()
    return handle


def _checked_read(native, handle, path, identity, volume, *, limit=_LIMIT):
    evidence = _inspect_child(native, handle, path, identity, volume)
    if not 1 <= evidence.size <= limit:
        raise _Refused(WindowsSnapshotStoreStatus.CORRUPT)
    envelope = native.read(handle, evidence.size + 1)
    if (type(envelope) is not bytes or len(envelope) != evidence.size
            or _inspect_child(native, handle, path, identity, volume) != evidence):
        raise _Refused()
    return envelope, evidence


def _decode(envelope: bytes, identity: _Identity) -> MemoryStorageSnapshotV1:
    decoded = unprotect_windows_memory_snapshot_v1(envelope)
    if type(decoded) is WindowsSnapshotUnprotectResultV1:
        if decoded.status is WindowsSnapshotProtectionStatus.INVALID_ENVELOPE:
            raise _Refused(WindowsSnapshotStoreStatus.CORRUPT)
        if (decoded.status is WindowsSnapshotProtectionStatus.OK
                and type(decoded.snapshot) is MemoryStorageSnapshotV1
                and decoded.snapshot.owner_namespace == identity.namespace):
            return decoded.snapshot
    raise _Refused()


def _encode(snapshot: MemoryStorageSnapshotV1, identity: _Identity) -> bytes:
    if type(snapshot) is not MemoryStorageSnapshotV1 or snapshot.owner_namespace != identity.namespace:
        raise _Refused()
    protected = protect_windows_memory_snapshot_v1(snapshot)
    if (type(protected) is not WindowsSnapshotProtectResultV1
            or protected.status is not WindowsSnapshotProtectionStatus.OK
            or type(protected.envelope) is not bytes or not 1 <= len(protected.envelope) <= _LIMIT):
        raise _Refused()
    try:
        ready = _decode(protected.envelope, identity)
    except _Refused:
        raise _Refused() from None
    if ready != snapshot:
        raise _Refused()
    return protected.envelope


@dataclass(slots=True)
class _Slot:
    name: str
    handle: int | None
    evidence: _Evidence
    data: bytes = field(repr=False)
    envelope: bytes = field(repr=False)
    predecessor: str | None = field(repr=False)
    revision: str = field(repr=False)

    def close(self, native):
        if self.handle is not None:
            handle, self.handle = self.handle, None
            native.close(handle)


def _frame(envelope: bytes, predecessor: str) -> bytes:
    prefix = _SLOT_MAGIC + bytes.fromhex(predecessor)
    digest = hashlib.sha256(prefix)
    digest.update(envelope)
    return prefix + digest.digest() + envelope


def _parse_slot(data: bytes, name: str) -> tuple[bytes, str | None]:
    if not data.startswith(_SLOT_MAGIC):
        if name == _LEAF and len(data) <= _LIMIT:
            return data, None  # existing initial snapshot
    elif _SLOT_HEADER < len(data) <= _SLOT_LIMIT:
        envelope = data[_SLOT_HEADER:]
        predecessor = data[len(_SLOT_MAGIC):_SLOT_PREFIX].hex()
        if _frame(envelope, predecessor) == data:
            return envelope, predecessor
    raise _Refused(WindowsSnapshotStoreStatus.CORRUPT)


def _read_slots(native, stack, parent, directory, identity, volume, *, update):
    slots = []
    for name in _SLOTS:
        # Request DELETE up front to retire this exact file after verification.
        # The handle still denies WRITE and DELETE sharing throughout.
        handle = native.open_child(parent, name, optional=True, delete_access=update)
        if handle is None:
            continue
        try:
            data, evidence = _checked_read(native, handle, directory + "\\" + name,
                                           identity, volume, limit=_SLOT_LIMIT)
            envelope, predecessor = _parse_slot(data, name)
            revision = _revision(data, evidence)
        except BaseException:
            native.close(handle)
            raise
        slot = _Slot(name, handle, evidence, data, envelope, predecessor, revision)
        stack.callback(slot.close, native)
        slots.append(slot)
    if len(slots) < 2:
        return (slots[0] if slots else None), None
    first, second = slots
    first_is_successor = first.predecessor == second.revision
    second_is_successor = second.predecessor == first.revision
    if first_is_successor == second_is_successor:
        raise _Refused(WindowsSnapshotStoreStatus.CONFLICT)
    return (first, second) if first_is_successor else (second, first)


def _require_empty(native, parent, directory, identity, volume, *, names=_SLOTS):
    for name in names:
        handle = native.open_child(parent, name, optional=True)
        if handle is not None:
            try:
                _inspect_child(native, handle, directory + "\\" + name, identity, volume)
            finally:
                native.close(handle)
            raise _Refused(WindowsSnapshotStoreStatus.CONFLICT)


def _check_slot(native, parent, directory, identity, volume, slot):
    path = directory + "\\" + slot.name
    if _inspect_child(native, slot.handle, path, identity, volume) != slot.evidence:
        raise _Refused(WindowsSnapshotStoreStatus.CONFLICT)
    current = native.open_child(parent, slot.name, optional=True, verify_prior=True)
    if current is None:
        raise _Refused(WindowsSnapshotStoreStatus.CONFLICT)
    try:
        data, evidence = _checked_read(native, current, path, identity, volume, limit=_SLOT_LIMIT)
        if evidence != slot.evidence or data != slot.data:
            raise _Refused(WindowsSnapshotStoreStatus.CONFLICT)
    finally:
        native.close(current)


def _check_writer(native, writer, directory, identity, volume):
    lock_path = directory + "\\" + _WRITER
    if _inspect_child(native, writer, lock_path, identity, volume).size != 0:
        raise _Refused()


def _retire_slot(native, parent, directory, identity, volume, writer, slot):
    _check_writer(native, writer, directory, identity, volume)
    _inspect_child(native, parent, directory, identity, volume, directory=True)
    _check_slot(native, parent, directory, identity, volume, slot)
    _same_identity(native, identity)
    try:
        native.mark_for_deletion(slot.handle)
        slot.close(native)
        remaining = native.open_child(parent, slot.name, optional=True)
        if remaining is not None:
            native.close(remaining)
            raise _Refused()
    except (_Refused, *_DLL_ERRORS):
        raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED) from None


def _publish(native, parent, directory, volume, identity, data, publication, *,
             writer, target=_LEAF, prior=None):
    name = ".pending-" + uuid4().hex + ".dpapi"
    temporary, destination = directory + "\\" + name, directory + "\\" + target
    limit = _LIMIT if prior is None else _SLOT_LIMIT
    _same_identity(native, identity)
    stage = native.open_child(parent, name, create=identity)
    original = None
    try:
        original = _inspect_child(native, stage, temporary, identity, volume)
        if original.size != 0:
            raise _Refused()
        native.write_and_flush(stage, data)
        copied, evidence = _checked_read(native, stage, temporary, identity, volume, limit=limit)
        if copied != data or evidence.file_id != original.file_id:
            raise _Refused()
        _same_identity(native, identity)
        _inspect_child(native, parent, directory, identity, volume, directory=True)
        _check_writer(native, writer, directory, identity, volume)
        if prior is not None:
            _check_slot(native, parent, directory, identity, volume, prior)
        if _inspect_child(native, stage, temporary, identity, volume) != evidence:
            raise _Refused()
        _same_identity(native, identity)
        publication.entered = True
        try:
            native.publish_new(stage, parent, target)
        except _PublicationRejected:
            publication.entered = False
            raise
        final = native.open_child(parent, target, verify_publication=True)
        try:
            copied, current = _checked_read(native, final, destination, identity, volume, limit=limit)
            if current != evidence or copied != data:
                raise _Refused()
            if prior is None:
                _require_empty(native, parent, directory, identity, volume, names=(_ALTERNATE,))
            else:
                _retire_slot(native, parent, directory, identity, volume, writer, prior)
        finally:
            native.close(final)
    except BaseException:
        # Cleanup after a definite failure only. Even an apparent temporary name
        # cannot authorize deletion after an ambiguous or successful rename.
        if not publication.entered:
            try:
                _same_identity(native, identity)
                current = _inspect_child(native, stage, temporary, identity, volume)
                if original is None or current.file_id != original.file_id:
                    raise _Refused()
                native.mark_for_deletion(stage)
            except (_Refused, *_DLL_ERRORS):
                raise _Refused(WindowsSnapshotStoreStatus.UNVERIFIED) from None
        raise
    finally:
        native.close(stage)


def _revision(data: bytes, evidence: _Evidence) -> str:
    digest = hashlib.sha256(b"Nayeon.Memory.V1 revision\0")
    digest.update(evidence.volume.to_bytes(8, "little"))
    digest.update(evidence.file_id)
    digest.update(data)
    return digest.hexdigest()


def _operate(native: _WindowsNative, snapshot=None, *, create=False, update=False,
             expected_revision=None) -> WindowsSnapshotLoadResultV1:
    """Private synthetic adapter seam. The public operations always use Win32."""
    publication = _Publication()
    try:
        if update and (type(expected_revision) is not str
                       or not re.fullmatch(r"[0-9a-f]{64}", expected_revision)):
            raise _Refused()
        identity = native.identity()
        envelope = _encode(snapshot, identity) if create or update else None
        _same_identity(native, identity)
        with ExitStack() as stack:
            parent, path, volume = _storage(native, stack, identity, create=create, update=update)
            if parent is None:
                result = WindowsSnapshotLoadResultV1(WindowsSnapshotStoreStatus.MISSING)
            elif create:
                _require_empty(native, parent, path, identity, volume)
                writer = _writer_guard(native, stack, parent, path, identity, volume)
                _require_empty(native, parent, path, identity, volume)
                _publish(native, parent, path, volume, identity, envelope, publication, writer=writer)
                result = WindowsSnapshotLoadResultV1(WindowsSnapshotStoreStatus.OK)
            else:
                writer = _writer_guard(native, stack, parent, path, identity, volume, exclusive=update)
                prior, older = _read_slots(native, stack, parent, path, identity, volume, update=update)
                if writer is None and _writer_guard(native, stack, parent, path, identity, volume,
                                                    exclusive=False) is not None:
                    # A writer entered while a legacy/empty directory was read.
                    raise _Refused(WindowsSnapshotStoreStatus.BUSY)
                if prior is None:
                    result = WindowsSnapshotLoadResultV1(WindowsSnapshotStoreStatus.MISSING)
                else:
                    _same_identity(native, identity)
                    if update and expected_revision != prior.revision:
                        raise _Refused(WindowsSnapshotStoreStatus.CONFLICT)
                    current_snapshot = _decode(prior.envelope, identity)
                    if older is not None:
                        _decode(older.envelope, identity)
                    if update:
                        if older is not None:
                            _check_slot(native, parent, path, identity, volume, prior)
                            _retire_slot(native, parent, path, identity, volume, writer, older)
                        target = _ALTERNATE if prior.name == _LEAF else _LEAF
                        data = _frame(envelope, prior.revision)
                        _publish(native, parent, path, volume, identity, data, publication,
                                 target=target, writer=writer, prior=prior)
                        result = WindowsSnapshotLoadResultV1(WindowsSnapshotStoreStatus.OK)
                    else:
                        result = WindowsSnapshotLoadResultV1(WindowsSnapshotStoreStatus.OK,
                                                             current_snapshot, prior.revision)
        _same_identity(native, identity)
        return result
    except _Refused as error:
        status = WindowsSnapshotStoreStatus.UNVERIFIED if publication.entered else error.status
    except _DLL_ERRORS:
        status = WindowsSnapshotStoreStatus.UNVERIFIED if publication.entered else WindowsSnapshotStoreStatus.REFUSED
    return WindowsSnapshotLoadResultV1(status)


def _run(snapshot=None, *, create=False, update=False, expected_revision=None) -> WindowsSnapshotLoadResultV1:
    if sys.platform != "win32":
        return WindowsSnapshotLoadResultV1(WindowsSnapshotStoreStatus.UNSUPPORTED_PLATFORM)
    try:
        native = _WindowsNative()
    except _DLL_ERRORS:
        return WindowsSnapshotLoadResultV1(WindowsSnapshotStoreStatus.REFUSED)
    return _operate(native, snapshot, create=create, update=update, expected_revision=expected_revision)


def load_windows_memory_snapshot_v1() -> WindowsSnapshotLoadResultV1:
    """Read the current snapshot without creating or repairing filesystem state."""
    return _run()


def create_windows_memory_snapshot_v1(snapshot: MemoryStorageSnapshotV1) -> WindowsSnapshotStoreStatus:
    """Publish into a missing slot once. An occupied slot is never overwritten."""
    return _run(snapshot, create=True).status


def update_windows_memory_snapshot_v1(
    snapshot: MemoryStorageSnapshotV1, *, expected_revision: str,
) -> WindowsSnapshotStoreStatus:
    """Publish a successor to a valid snapshot at the revision returned by load.

    A conflict or busy result requires a fresh load before another decision.
    An unverified result may have published and requires reconciliation.
    """
    return _run(snapshot, update=True, expected_revision=expected_revision).status
