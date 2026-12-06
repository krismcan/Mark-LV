"""Windows NTFS custody for the private Memory mutation journal.

Publication orders synchronous file write/flush, staging readback, relative
no-replace rename, and independent destination readback. The current slot
stays pinned. Only an authenticated predecessor may be retired to free the
other name. A process exit can leave one or two authenticated slots and an
unreferenced encrypted stage. Stages are never discovered or scavenged.

The private transaction candidate targets process termination with Windows and
NTFS still running. Power loss, rollback, backup restore and hostile code
executing as the owner, SYSTEM or administrators are outside that model. A lone
slot cannot establish that a newer slot was never removed. The transaction owns
snapshot ordering and acknowledgement. Ordinary journal turns remain inert.
"""
from __future__ import annotations

from contextlib import AbstractContextManager, ExitStack, contextmanager
import ctypes
from ctypes import wintypes as w
from dataclasses import dataclass
from hashlib import sha256
import re
import sys
from threading import current_thread
from uuid import uuid4

from . import windows_journal_protection as _protection
from . import windows_snapshot_store as _fs
from .contracts import MemoryContractError, _identifier
from .mutation_journal import (
    JournalBusy,
    JournalRejected,
    MutationAuditV1,
    MutationJournalV1,
    decode_mutation_journal_v1,
    encode_mutation_journal_v1,
    snapshot_commitment_v1,
)
from .storage_snapshot import MemoryStorageSnapshotV1
from .windows_owner_identity import (
    _TOKEN_QUERY, _close_token, _namespace_from_process_token, _require_open_handle,
    _require_unimpersonated_thread,
)
from .windows_snapshot_protection import _wipe


_DIRECTORY = "Nayeon.Memory.Journal.V1"
_KEY = "commitment-key.dpapi"
# These names are local to the separate journal directory. Reuse the exact
# vetted relative-create/share/rename allowlists of the native snapshot helper.
_SLOTS = _fs._SLOTS
_WRITER = _fs._WRITER
_LIMIT = _protection.MAX_WINDOWS_JOURNAL_ENVELOPE_BYTES
_NO_PREDECESSOR = bytes(32)
_ERRORS = (_fs._Refused, _protection._ProtectionRefused, MemoryContractError, *_fs._DLL_ERRORS)


class _CustodyRefused(Exception):
    """Custody or publication could not be verified. Reopen under a new guard."""


def _production_memory_release_qualified() -> bool:
    # Source-controlled activation after exact Windows release qualification.
    # No configuration, environment value or caller flag participates.
    return False


class _TokenStatistics(ctypes.Structure):
    _fields_ = [
        ("token_id", ctypes.c_uint64), ("authentication_id", ctypes.c_uint64),
        ("expiration", ctypes.c_int64), ("token_type", w.DWORD),
        ("impersonation_level", w.DWORD), ("dynamic_charged", w.DWORD),
        ("dynamic_available", w.DWORD), ("group_count", w.DWORD),
        ("privilege_count", w.DWORD), ("modified_id", ctypes.c_uint64),
    ]


def _logon_session(tokens, identity):
    _require_unimpersonated_thread(tokens)
    token = w.HANDLE()
    process = tokens.current_process()
    if not process or not tokens.open_process_token(process, _TOKEN_QUERY, ctypes.byref(token)):
        raise _fs._Refused()
    _require_open_handle(token)
    try:
        if _namespace_from_process_token(tokens, token) != identity.namespace:
            raise _fs._Refused()
        returned, session, stats = w.DWORD(), w.DWORD(), _TokenStatistics()
        for field, value in ((12, session), (10, stats)):  # TokenSessionId, TokenStatistics
            size = ctypes.sizeof(value)
            if (not tokens.token_information(token, field, ctypes.byref(value), size,
                                             ctypes.byref(returned))
                    or returned.value != size):
                raise _fs._Refused()
    finally:
        _close_token(tokens, token)
    _require_unimpersonated_thread(tokens)
    return session.value, stats.authentication_id


class _ProductionNative(_fs._WindowsNative):
    """Bind the fixed LocalAppData endpoint to an interactive root and logon."""

    def __init__(self, hwnd, *, require_current):
        if not _production_memory_release_qualified() or sys.platform != "win32":
            raise _CustodyRefused()
        # Borrow only the existing read-only desktop/session acquisition.
        from nayeon.services.windows_desktop import _WindowsNative as DesktopQueries

        super().__init__()
        self._thread = current_thread()
        self._hwnd = hwnd
        self._require_current = require_current
        self._desktop = DesktopQueries()
        self._provisioning = None
        self._lost = False
        self._require_current()
        self._account = super().identity()
        self._session = self._sample_session()
        self._folder = super().known_folder()
        self._profile_id = None
        with ExitStack() as stack:
            handle, path, volume = _fs._profile(self, stack, self._account)
            evidence = _fs._inspect_child(self, handle, path, self._account, volume,
                                          directory=True, policy="profile")
            self._profile_id = evidence.volume, evidence.file_id
            self.identity()

    def _sample_session(self):
        desktop = self._desktop
        pid = w.DWORD()
        tid = desktop.u.GetWindowThreadProcessId(self._hwnd, ctypes.byref(pid))
        context = desktop.context()
        session, logon = _logon_session(self._tokens, self._account)
        if (not tid or tid != desktop.k.GetCurrentThreadId()
                or not pid.value or pid.value != desktop.k.GetCurrentProcessId()
                or not desktop.u.IsWindowVisible(self._hwnd)
                or not context.valid() or not logon or session != context.session):
            raise _fs._Refused()
        return pid.value, tid, context, logon

    def identity(self):
        if (not _production_memory_release_qualified() or current_thread() is not self._thread
                or self._lost):
            raise _fs._Refused()
        self._require_current()
        try:
            if super().identity() != self._account or self._sample_session() != self._session:
                raise _fs._Refused()
        except Exception:
            self._lost = True
            raise _fs._Refused() from None
        return self._account

    def known_folder(self):
        self.identity()
        try:
            if super().known_folder() != self._folder:
                raise _fs._Refused()
        except _ERRORS:
            self._lost = True
            raise _fs._Refused() from None
        return self._folder

    def inspect(self, handle, path, identity, *, directory=False, policy="private"):
        evidence = super().inspect(handle, path, identity, directory=directory, policy=policy)
        if policy == "profile" and (identity != self._account or path != self._folder
                or (self._profile_id is not None
                    and (evidence.volume, evidence.file_id) != self._profile_id)):
            self._lost = True
            raise _fs._Refused()
        return evidence

    def _before_effect(self):
        self._require_current(effect=True, provisioning=self._provisioning is not None)
        self.known_folder()

    def open_child(self, parent, name, *, create=None, **kwargs):
        if create is not None:
            self._before_effect()
        return super().open_child(parent, name, create=create, **kwargs)

    def write_and_flush(self, handle, envelope):
        self._before_effect()
        super().write_and_flush(handle, envelope)

    def publish_new(self, handle, parent, name=_fs._LEAF):
        self._before_effect()
        super().publish_new(handle, parent, name)

    def mark_for_deletion(self, handle):
        self._before_effect()
        super().mark_for_deletion(handle)


class _IsolatedNative(_fs._WindowsNative):
    """Native operations restricted to the host's exact private fixture root."""

    def __init__(self, folder: str, identity: _fs._Identity, root: _fs._Evidence):
        try:
            leaf = _fs._profile_parts(folder)[-1]
            if (not re.fullmatch(r"\.nayeon-(?:transaction|journal)-test-[0-9a-f]{32}", leaf)
                    or type(identity) is not _fs._Identity or type(root) is not _fs._Evidence):
                raise _CustodyRefused()
            super().__init__()
            self._folder, self._account, self._root = folder, identity, root
            self._thread = current_thread()
            self._provisioning = None
            self.identity()
        except _ERRORS:
            raise _CustodyRefused() from None

    def known_folder(self):
        return self._folder

    def identity(self):
        if current_thread() is not self._thread or super().identity() != self._account:
            raise _fs._Refused()
        return self._account

    def inspect(self, handle, path, identity, *, directory=False, policy="private"):
        if policy == "profile":
            if path != self._folder or identity != self._account or not directory:
                raise _fs._Refused()
            evidence = super().inspect(handle, path, identity, directory=True, policy="private")
            if (evidence.volume, evidence.file_id) != (self._root.volume, self._root.file_id):
                raise _fs._Refused()
            return evidence
        return super().inspect(handle, path, identity, directory=directory, policy=policy)


@dataclass(slots=True, repr=False)
class _ProvisioningAdmission:
    identity: _fs._Identity
    profile: tuple[int, str, int]
    target: _ProvisioningTarget | None
    spent: bool = False


@dataclass(frozen=True, slots=True, repr=False)
class _ProvisioningTarget:
    volume: int
    file_id: bytes


def _candidate_native(native):
    return type(native) is _IsolatedNative or (
        type(native) is _ProductionNative and _production_memory_release_qualified())


def _absent_target(native, stack, identity, binding):
    """Only an exact missing directory is absent. Any snapshot custody blocks setup."""
    profile, path, volume = binding
    evidence = _fs._inspect_child(native, profile, path, identity, volume,
                                  directory=True, policy="profile")
    for name in (_DIRECTORY, _fs._DIRECTORY):
        handle = native.open_child(profile, name, directory=True, optional=True)
        if handle is not None:
            stack.callback(native.close, handle)
            if name == _DIRECTORY:
                return None
            raise _CustodyRefused()
    _fs._same_identity(native, identity)
    return _ProvisioningTarget(evidence.volume, evidence.file_id)


def _probe_provisioning(native, owner_namespace):
    """Read-only setup probe. None means authenticated existing custody."""
    if not _candidate_native(native):
        raise _CustodyRefused()
    try:
        with ExitStack() as stack:
            identity = native.identity()
            if identity.namespace != owner_namespace:
                raise _CustodyRefused()
            profile = _fs._profile(native, stack, identity)
            target = _absent_target(native, stack, identity, profile)
            if target is None:
                with _Guard(native, owner_namespace):
                    pass
        _fs._same_identity(native, identity)
        return target
    except _ERRORS:
        raise _CustodyRefused() from None


@contextmanager
def _admit_create_only_provisioning(native, owner_namespace, *, target=None):
    """Controlled host entry for one create-only operation in this root tenure."""
    if (not _candidate_native(native) or native._provisioning is not None
            or (target is not None and type(target) is not _ProvisioningTarget)
            or (type(native) is _ProductionNative and target is None)):
        raise _CustodyRefused()
    try:
        if type(native) is _ProductionNative:
            native._require_current(effect=True, provisioning=True)
        _identifier(owner_namespace)
        with ExitStack() as stack:
            identity = native.identity()
            if identity.namespace != owner_namespace:
                raise _CustodyRefused()
            profile = _fs._profile(native, stack, identity)
            _fs._same_identity(native, identity)
            if target is not None and _absent_target(native, stack, identity, profile) != target:
                raise _CustodyRefused()
            admission = _ProvisioningAdmission(identity, profile, target)
            native._provisioning = admission
            try:
                yield admission
            finally:
                native._provisioning = None
    except _ERRORS:
        raise _CustodyRefused() from None


def _digest(purpose: bytes, *parts: bytes) -> bytes:
    digest = sha256(b"Nayeon.Memory.Journal.V1\x00" + purpose + b"\x00")
    for part in parts:
        digest.update(part)
    return digest.digest()


def _legal_successor(current: MutationJournalV1, new: MutationJournalV1) -> bool:
    if new.revision != current.revision + 1 or new.audit is None:
        return False
    try:
        if current.evidence is not None:
            return current.finish(new.audit.stage) == new
        return new.evidence is not None and current.claim(new.audit, new.evidence) == new
    except MemoryContractError:
        return False


@dataclass(slots=True, repr=False)
class _Slot:
    name: str
    handle: int | None
    evidence: _fs._Evidence
    envelope: bytes
    encoded: bytes
    predecessor: bytes
    state: MutationJournalV1

    def close(self, native):
        if self.handle is not None:
            handle, self.handle = self.handle, None
            native.close(handle)


class _Custody:
    def __init__(self, native, parent, directory, profile, identity, writer):
        self.native, self.parent, self.directory = native, parent, directory
        self.profile, self.profile_path, self.volume = profile
        self.identity, self.writer = identity, writer
        self.owner = identity.namespace
        self.profile_id = self.inspect_profile().file_id
        self.directory_evidence = self.inspect(parent, directory=True)
        self.writer_evidence = self.inspect(writer, _WRITER)
        if self.writer_evidence.size != 0:
            raise _CustodyRefused()
        self.anchor = _digest(b"anchor", self.volume.to_bytes(8, "little"),
                              self.directory_evidence.file_id, self.writer_evidence.file_id)

    def inspect_profile(self):
        return _fs._inspect_child(self.native, self.profile, self.profile_path, self.identity,
                                  self.volume, directory=True, policy="profile")

    def inspect(self, handle, name=None, *, directory=False):
        path = self.directory if name is None else self.directory + "\\" + name
        return _fs._inspect_child(self.native, handle, path, self.identity, self.volume,
                                  directory=directory)

    def read(self, handle, name):
        return _fs._checked_read(self.native, handle, self.directory + "\\" + name,
                                 self.identity, self.volume, limit=_LIMIT)

    def open(self, name, **kwargs):
        return self.native.open_child(self.parent, name, **kwargs)

    def check(self):
        _fs._same_identity(self.native, self.identity)
        # Directory size may change during writes. File identity may not.
        folder = _fs._profile_parts(self.native.known_folder())
        if (folder[0] + "\\".join(folder[1:]) != self.profile_path
                or self.inspect_profile().file_id != self.profile_id
                or self.inspect(self.parent, directory=True).file_id != self.directory_evidence.file_id
                or self.inspect(self.writer, _WRITER) != self.writer_evidence):
            raise _CustodyRefused()

    def key_context(self, evidence):
        return _digest(b"key file", self.anchor, evidence.file_id)

    def provision_key(self):
        self.check()
        handle = self.open(_KEY, create=self.identity)
        try:
            initial = self.inspect(handle, _KEY)
            if initial.size != 0:
                raise _CustodyRefused()
            envelope = _protection._protect_new_key(owner=self.owner, context=self.key_context(initial))
            self.check()
            self.native.write_and_flush(handle, envelope)
            result, evidence = self.read(handle, _KEY)
            if result != envelope or evidence.file_id != initial.file_id:
                raise _CustodyRefused()
        finally:
            self.native.close(handle)
        return envelope, evidence


class _Turn:
    def __init__(self, custody: _Custody, stack: ExitStack, *, provisioned_key=None):
        self._custody = custody
        self._thread = current_thread()
        self._active = True
        self._working = False
        self._failed = False
        self._key_handle = custody.open(_KEY)
        stack.callback(custody.native.close, self._key_handle)
        self._key, self._key_evidence = custody.read(self._key_handle, _KEY)
        if provisioned_key is not None and (self._key, self._key_evidence) != provisioned_key:
            raise _CustodyRefused()
        self._record_anchor = _digest(b"record anchor", custody.anchor,
                                      self._key_evidence.file_id, self._key)
        key = self._unwrap_key()
        _wipe(key)
        self._check()

    def _unwrap_key(self):
        custody = self._custody
        return _protection._unprotect_key(self._key, owner=custody.owner,
                                           context=custody.key_context(self._key_evidence))

    def _check(self):
        custody = self._custody
        custody.check()
        if custody.inspect(self._key_handle, _KEY) != self._key_evidence:
            raise _CustodyRefused()

    @contextmanager
    def _use(self):
        if (current_thread() is not self._thread or not self._active
                or self._working or self._failed):
            raise _CustodyRefused()
        self._working = True
        try:
            self._check()
            yield
            self._check()
        except _ERRORS:
            self._failed = True
            raise _CustodyRefused() from None
        except BaseException:
            self._failed = True
            raise
        finally:
            self._working = False

    def _context(self, evidence):
        return _digest(b"record file", self._record_anchor, evidence.file_id)

    def _decode(self, envelope, evidence):
        return _protection._unprotect_state(envelope, owner=self._custody.owner,
                                             context=self._context(evidence))

    def _read_slots(self, stack):
        custody = self._custody
        slots = []
        for index, name in enumerate(_SLOTS):
            handle = custody.open(name, optional=True, delete_access=True)
            if handle is None:
                continue
            try:
                envelope, evidence = custody.read(handle, name)
                encoded, predecessor = self._decode(envelope, evidence)
                state = decode_mutation_journal_v1(encoded, owner_namespace=custody.owner)
                if state.revision % 2 != index:
                    raise _CustodyRefused()
            except BaseException:
                custody.native.close(handle)
                raise
            slot = _Slot(name, handle, evidence, envelope, encoded, predecessor, state)
            stack.callback(slot.close, custody.native)
            slots.append(slot)
        if len(slots) < 2:
            return (slots[0] if slots else None), None
        older, current = sorted(slots, key=lambda slot: slot.state.revision)
        if (current.predecessor != _digest(b"predecessor", older.envelope)
                or not _legal_successor(older.state, current.state)):
            raise _CustodyRefused()
        return current, older

    def _recheck_slot(self, slot):
        custody = self._custody
        if custody.inspect(slot.handle, slot.name) != slot.evidence:
            raise _CustodyRefused()
        handle = custody.open(slot.name, verify_prior=True)
        try:
            if custody.read(handle, slot.name) != (slot.envelope, slot.evidence):
                raise _CustodyRefused()
        finally:
            custody.native.close(handle)

    def _require_empty(self, name):
        custody = self._custody
        handle = custody.open(name, optional=True)
        if handle is not None:
            custody.native.close(handle)
            raise _CustodyRefused()

    def _retire_predecessor(self, older, current):
        custody = self._custody
        self._check()
        self._recheck_slot(current)
        self._recheck_slot(older)
        self._check()
        custody.native.mark_for_deletion(older.handle)
        older.close(custody.native)
        self._require_empty(older.name)

    def _stage(self, encoded, target, prior):
        custody = self._custody
        native = custody.native
        predecessor = _NO_PREDECESSOR if prior is None else _digest(b"predecessor", prior.envelope)
        stage_name = ".pending-" + uuid4().hex + ".dpapi"
        self._check()
        stage = custody.open(stage_name, create=custody.identity)
        initial = None
        rename_entered = False
        try:
            initial = custody.inspect(stage, stage_name)
            if initial.size != 0:
                raise _CustodyRefused()
            envelope = _protection._protect_state(encoded, predecessor, owner=custody.owner,
                                                   context=self._context(initial))
            self._check()
            native.write_and_flush(stage, envelope)
            copied, evidence = custody.read(stage, stage_name)
            if (copied != envelope or evidence.file_id != initial.file_id
                    or self._decode(copied, evidence) != (encoded, predecessor)):
                raise _CustodyRefused()
            if prior is None:
                self._require_empty(_SLOTS[1])
            else:
                self._recheck_slot(prior)
            if custody.inspect(stage, stage_name) != evidence:
                raise _CustodyRefused()
            self._check()
            rename_entered = True
            try:
                native.publish_new(stage, custody.parent, target)
            except _fs._PublicationRejected:
                rename_entered = False
                raise
            final = custody.open(target, verify_publication=True)
            try:
                copied, published = custody.read(final, target)
                if ((copied, published) != (envelope, evidence)
                        or self._decode(copied, published) != (encoded, predecessor)):
                    raise _CustodyRefused()
                if prior is None:
                    self._require_empty(_SLOTS[1])
                else:
                    self._recheck_slot(prior)
                self._check()
            finally:
                native.close(final)
        except BaseException:
            if not rename_entered and initial is not None:
                self._check()
                if custody.inspect(stage, stage_name).file_id != initial.file_id:
                    raise _CustodyRefused() from None
                native.mark_for_deletion(stage)
            raise
        finally:
            native.close(stage)
        return envelope, evidence

    def load(self) -> bytes:
        with self._use(), ExitStack() as stack:
            current, _ = self._read_slots(stack)
            if current is None:
                raise _CustodyRefused()
            return current.encoded

    def commitment(self, audit: MutationAuditV1, *, prior_revision: str | None,
                   snapshot: MemoryStorageSnapshotV1) -> bytes:
        with self._use():
            key = self._unwrap_key()
            try:
                # The frozen codec helper requires immutable bytes. Wipe our
                # mutable copy. Python and platform-managed copies may remain.
                return snapshot_commitment_v1(bytes(key), owner_namespace=self._custody.owner,
                                              audit=audit, prior_revision=prior_revision, snapshot=snapshot)
            finally:
                _wipe(key)

    def publish(self, encoded_state: bytes, *, expected_revision: int) -> JournalRejected:
        """Refuse before a write until exact crash-ordering admission is qualified."""
        with self._use():
            return JournalRejected.REFUSED

    def _publish_verified(self, encoded_state: bytes, *, expected_revision: int) -> JournalRejected | None:
        """Publish and reopen both exact slots while retaining exclusive custody."""
        with self._use():
            with ExitStack() as stack:
                current, older = self._read_slots(stack)
                if current is None:
                    raise _CustodyRefused()
                if type(expected_revision) is not int:
                    return JournalRejected.REFUSED
                if expected_revision != current.state.revision:
                    return JournalRejected.CONFLICT
                try:
                    state = decode_mutation_journal_v1(encoded_state, owner_namespace=self._custody.owner)
                except MemoryContractError:
                    return JournalRejected.REFUSED
                if not _legal_successor(current.state, state):
                    return JournalRejected.REFUSED
                if older is not None:
                    self._retire_predecessor(older, current)
                target = _SLOTS[state.revision % 2]
                published = self._stage(encoded_state, target, current)
            self._verify_publication(target, published, encoded_state, prior=current)
        return None

    def _verify_publication(self, target, published, encoded, *, prior=None):
        with ExitStack() as stack:
            current, older = self._read_slots(stack)
            if (current is None or current.name != target or current.encoded != encoded
                    or (current.envelope, current.evidence) != published):
                raise _CustodyRefused()
            if prior is None:
                if older is not None:
                    raise _CustodyRefused()
            elif (older is None or older.name != prior.name
                  or (older.envelope, older.evidence) != (prior.envelope, prior.evidence)):
                raise _CustodyRefused()


def _open_custody(native, stack, owner, *, provisioning=None):
    _identifier(owner)
    if type(native) in (_fs._WindowsNative, _ProductionNative) and not _candidate_native(native):
        # The unadapted native adapter resolves the real LocalAppData root.
        raise _CustodyRefused()
    identity = native.identity()
    if identity.namespace != owner:
        raise _CustodyRefused()
    if provisioning is None:
        binding = _fs._profile(native, stack, identity)
    else:
        if (not _candidate_native(native) or type(provisioning) is not _ProvisioningAdmission
                or native._provisioning is not provisioning or provisioning.spent
                or provisioning.identity != identity):
            raise _CustodyRefused()
        provisioning.spent = True
        binding = provisioning.profile
        profile, path, volume = binding
        _fs._inspect_child(native, profile, path, identity, volume, directory=True, policy="profile")
        if (provisioning.target is not None
                and _absent_target(native, stack, identity, binding) != provisioning.target):
            raise _CustodyRefused()
    profile, path, volume = binding
    _fs._same_identity(native, identity)
    if provisioning is not None:
        # FILE_CREATE only. A crash or stale provisioning attempt leaves the
        # directory for explicit review, even if it is empty.
        parent = native.open_child(profile, _DIRECTORY, directory=True, create=identity, add_file=True)
    else:
        parent = native.open_child(profile, _DIRECTORY, directory=True, add_file=True)
    stack.callback(native.close, parent)
    directory = path + "\\" + _DIRECTORY
    _fs._inspect_child(native, parent, directory, identity, volume, directory=True)
    _fs._same_identity(native, identity)
    try:
        if provisioning is not None:
            writer = native.open_child(parent, _WRITER, create=identity, exclusive=True)
        else:
            writer = native.open_child(parent, _WRITER, exclusive=True)
    except _fs._Refused as error:
        if error.status is _fs.WindowsSnapshotStoreStatus.BUSY:
            raise JournalBusy() from None
        raise
    stack.callback(native.close, writer)
    return _Custody(native, parent, directory, binding, identity, writer)


@contextmanager
def _hold(native, owner_namespace):
    body_error = None
    try:
        with ExitStack() as stack:
            custody = _open_custody(native, stack, owner_namespace)
            turn = _Turn(custody, stack)
            try:
                turn.load()  # Require authenticated, unambiguous state before yielding authority.
                try:
                    yield turn
                except BaseException as error:
                    body_error = error
                    raise
                turn._check()
            finally:
                turn._active = False
    except _ERRORS as error:
        if error is body_error:
            raise
        raise _CustodyRefused() from None


class _Guard(AbstractContextManager):
    """A synchronous turn tied to the caller thread and exclusive kernel handle."""

    def __init__(self, native, owner_namespace):
        self._context = _hold(native, owner_namespace)
        self._thread = current_thread()
        self._turn = None

    def __enter__(self):
        if current_thread() is not self._thread or self._turn is not None:
            raise _CustodyRefused()
        self._turn = self._context.__enter__()
        return self._turn

    def __exit__(self, *exc):
        if current_thread() is not self._thread or self._turn is None or self._turn._working:
            raise _CustodyRefused()
        return self._context.__exit__(*exc)


def _provision(native, owner_namespace: str, *, admission=None) -> None:
    """Create-only provisioning. The native candidate requires a live admission."""
    try:
        if type(admission) is not _ProvisioningAdmission:
            raise _CustodyRefused()
        with ExitStack() as stack:
            custody = _open_custody(native, stack, owner_namespace, provisioning=admission)
            provisioned_key = custody.provision_key()
            turn = _Turn(custody, stack, provisioned_key=provisioned_key)
            try:
                encoded = encode_mutation_journal_v1(MutationJournalV1(custody.owner))
                with turn._use():
                    for name in _SLOTS:
                        turn._require_empty(name)
                    published = turn._stage(encoded, _SLOTS[0], None)
                    turn._verify_publication(_SLOTS[0], published, encoded)
            finally:
                turn._active = False
    except _ERRORS:
        raise _CustodyRefused() from None
