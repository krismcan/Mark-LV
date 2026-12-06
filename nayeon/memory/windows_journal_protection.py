"""Private current-user DPAPI envelopes for the Windows Memory journal.

V1 binds the purpose, current owner, and exact custody context as DPAPI
entropy and inside the plaintext. A fresh envelope MAC key also authenticates
the exact wire image and recovered payload before the journal codec runs.
The commitment key is a separate random secret in its own envelope.
"""
from __future__ import annotations

import hmac
from os import urandom
from struct import Struct
import sys

from .contracts import MemoryContractError, _identifier
from .mutation_journal import (
    MAX_JOURNAL_BYTES,
    decode_mutation_journal_v1,
    encode_mutation_journal_v1,
)
from . import windows_snapshot_protection as _dpapi


_MAGIC = b"NYMEMJP\x00"
_VERSION = 1
_STATE = 1
_KEY = 2
_HEADER = Struct("<8sBBI")
_DOMAIN = b"nayeon.personal.memory.journal.dpapi\x00"
_DIGEST_BYTES = 32
_ZERO = bytes(_DIGEST_BYTES)
_MAX_BODY_BYTES = _DIGEST_BYTES + MAX_JOURNAL_BYTES
_MAX_CLEAR_BYTES = len(_DOMAIN) + 2 + 16 + 2 * _DIGEST_BYTES + _MAX_BODY_BYTES
_MAX_DPAPI_BYTES = _MAX_CLEAR_BYTES + 4096
_MIN_ENVELOPE_BYTES = _HEADER.size + _dpapi._MIN_PROTECTED_BYTES + _DIGEST_BYTES
MAX_WINDOWS_JOURNAL_ENVELOPE_BYTES = _HEADER.size + _MAX_DPAPI_BYTES + _DIGEST_BYTES
_ERRORS = (_dpapi._Refusal, MemoryContractError, *_dpapi._NATIVE_ERRORS)


class _ProtectionRefused(Exception):
    """An envelope or its current-user DPAPI operation could not be verified."""


def _binding(owner: str, context: bytes, purpose: int) -> bytes:
    _identifier(owner)
    if sys.platform != "win32" or type(context) is not bytes or len(context) != _DIGEST_BYTES:
        raise _ProtectionRefused()
    return _DOMAIN + bytes((_VERSION, purpose)) + bytes.fromhex(owner) + context


def _state_bytes(encoded: bytes, predecessor: bytes, owner: str) -> None:
    state = decode_mutation_journal_v1(encoded, owner_namespace=owner)
    if (type(predecessor) is not bytes or len(predecessor) != _DIGEST_BYTES
            or (predecessor == _ZERO) != (state.revision == 0)
            or encode_mutation_journal_v1(state) != encoded):
        raise _ProtectionRefused()


def _seal(body: bytearray, owner: str, context: bytes, purpose: int) -> bytes:
    binding = _binding(owner, context, purpose)
    _dpapi._require_same_owner(owner)
    mac_key = bytearray(urandom(_DIGEST_BYTES))
    try:
        clear = bytearray(binding)
        try:
            clear.extend(mac_key)
            clear.extend(body)
            ciphertext = _dpapi._dpapi(_dpapi._load_dpapi(), encrypt=True, source=clear,
                                       binding=binding, owner=owner)
        finally:
            _dpapi._wipe(clear)
        if len(ciphertext) > _MAX_DPAPI_BYTES or not _dpapi._is_user_dpapi_blob(ciphertext):
            raise _ProtectionRefused()
        signed = _HEADER.pack(_MAGIC, _VERSION, purpose, len(ciphertext)) + bytes(ciphertext)
        tag = _dpapi._tag(mac_key, signed, body)
        _dpapi._require_same_owner(owner)
        return signed + tag
    finally:
        _dpapi._wipe(mac_key)


def _open(envelope: bytes, owner: str, context: bytes, purpose: int) -> bytearray:
    if (type(envelope) is not bytes
            or not _MIN_ENVELOPE_BYTES <= len(envelope) <= MAX_WINDOWS_JOURNAL_ENVELOPE_BYTES):
        raise _ProtectionRefused()
    magic, version, kind, size = _HEADER.unpack_from(envelope)
    signed = memoryview(envelope)[:-_DIGEST_BYTES]
    ciphertext = signed[_HEADER.size:]
    if ((magic, version, kind, size) != (_MAGIC, _VERSION, purpose, len(ciphertext))
            or not _dpapi._is_user_dpapi_blob(ciphertext)):
        raise _ProtectionRefused()
    binding = _binding(owner, context, purpose)
    _dpapi._require_same_owner(owner)
    clear = _dpapi._dpapi(_dpapi._load_dpapi(), encrypt=False, source=bytearray(ciphertext),
                          binding=binding, owner=owner)
    try:
        key_end = len(binding) + _DIGEST_BYTES
        size = len(clear) - key_end
        if (not clear.startswith(binding) or not 1 <= size <= _MAX_BODY_BYTES
                or (purpose == _KEY and size != _DIGEST_BYTES)):
            raise _ProtectionRefused()
        mac_key = clear[len(binding):key_end]
        try:
            body = memoryview(clear)[key_end:]
            if not hmac.compare_digest(_dpapi._tag(mac_key, signed, body),
                                       envelope[-_DIGEST_BYTES:]):
                raise _ProtectionRefused()
        finally:
            _dpapi._wipe(mac_key)
        _dpapi._require_same_owner(owner)
        return bytearray(body)
    finally:
        _dpapi._wipe(clear)


def _protect_state(encoded: bytes, predecessor: bytes, *, owner: str, context: bytes) -> bytes:
    try:
        _state_bytes(encoded, predecessor, owner)
        body = bytearray(predecessor)
        try:
            body.extend(encoded)
            return _seal(body, owner, context, _STATE)
        finally:
            _dpapi._wipe(body)
    except _ERRORS:
        raise _ProtectionRefused() from None


def _unprotect_state(envelope: bytes, *, owner: str, context: bytes) -> tuple[bytes, bytes]:
    try:
        body = _open(envelope, owner, context, _STATE)
        try:
            view = memoryview(body)
            predecessor = bytes(view[:_DIGEST_BYTES])
            encoded = bytes(view[_DIGEST_BYTES:])
            _state_bytes(encoded, predecessor, owner)
            return encoded, predecessor
        finally:
            _dpapi._wipe(body)
    except _ERRORS:
        raise _ProtectionRefused() from None


def _protect_new_key(*, owner: str, context: bytes) -> bytes:
    try:
        key = bytearray(urandom(_DIGEST_BYTES))
        try:
            if key == _ZERO:
                raise _ProtectionRefused()
            return _seal(key, owner, context, _KEY)
        finally:
            _dpapi._wipe(key)
    except _ERRORS:
        raise _ProtectionRefused() from None


def _unprotect_key(envelope: bytes, *, owner: str, context: bytes) -> bytearray:
    """The trusted caller owns the returned mutable buffer and must wipe it."""
    try:
        key = _open(envelope, owner, context, _KEY)
        if key == _ZERO:
            _dpapi._wipe(key)
            raise _ProtectionRefused()
        return key
    except _ERRORS:
        raise _ProtectionRefused() from None
