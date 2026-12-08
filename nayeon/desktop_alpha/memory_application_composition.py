"""Root-owned composition for explicit Local Memory management.

The fixed release gate selects the native candidate. Each admitted turn
binds the management owner to the same account and journal/snapshot transaction.
"""

from __future__ import annotations

from contextlib import contextmanager
import sys
from threading import current_thread
from time import monotonic_ns, time_ns
import tkinter as tk
from weakref import WeakMethod, ref


class _WindowsMemoryPorts:
    """The fixed Windows endpoints. UI visibility does not authorize a call."""

    entry_available = False

    @staticmethod
    def _require_qualified_admission() -> None:
        raise PermissionError("Production Memory admission is unavailable")

    def admit(self, operation):
        self._require_qualified_admission()

    def load(self):
        self._require_qualified_admission()

    def create(self, snapshot):
        self._require_qualified_admission()

    def update(self, snapshot, *, expected_revision):
        self._require_qualified_admission()


def _create_memory_application(root, *, is_idle):
    from nayeon.memory.windows_mutation_journal import _production_memory_release_qualified

    if sys.platform == "win32" and _production_memory_release_qualified():
        return _ReleaseCandidateMemoryApplication(root, is_idle=is_idle)
    return _MemoryApplication(root, is_idle=is_idle, ports=_WindowsMemoryPorts())


class _MemoryApplication:
    """Keep one management host per application root, across window tenures."""

    def __init__(self, root, *, is_idle, ports):
        self._creator = current_thread()
        self._root = root
        # The dormant composition must not add an application/Tk reference cycle.
        self._read_idle = WeakMethod(is_idle)
        self._ports = ports
        self._host = None
        self._tenure = self._namespace = None
        self._opening = self._retiring = self._blocked = False

    def _thread(self):
        if current_thread() is not self._creator:
            raise RuntimeError("WRONG_THREAD")

    def _is_idle(self):
        current = self._read_idle()
        return current is not None and current()

    @property
    def available(self):
        self._thread()
        return self._ports.entry_available is True and not self._blocked

    @property
    def transitioning(self):
        self._thread()
        return self._opening or self._retiring

    def _make_host(self):
        return self._compose_host()

    def _compose_host(self, *, store=None, local_admission=None, journal=None, read_pending=None,
                      probe_setup=None, provision_setup=None):
        from nayeon.desktop_alpha.memory_management_window import MemoryManagementHost
        from nayeon.memory.management_owner import _MemoryManagementOwner

        def utc_seconds():
            return time_ns() // 1_000_000_000

        def owner_factory(host):
            return _MemoryManagementOwner(host=host, store=self._ports if store is None else store,
                                          journal=journal,
                                          monotonic_ns=monotonic_ns, utc_seconds=utc_seconds)

        return MemoryManagementHost(self._root, owner_factory=owner_factory,
                                    admission=self._admit, monotonic_clock=monotonic_ns,
                                    utc_seconds=utc_seconds,
                                    local_admission=local_admission, read_pending=read_pending,
                                    probe_setup=probe_setup, provision_setup=provision_setup)

    def open(self, prepare):
        self._thread()
        if not self.available:
            return
        host = self._host
        if self.transitioning or (host is not None and host._turn is not None):
            # A nested request revokes the interrupted admission or review.
            self.revoke()
            return
        if self._tenure is not None:
            return
        self._opening = True
        self._tenure = tenure = object()
        opened = False
        try:
            if not prepare(lambda: self._tenure is tenure) or self._tenure is not tenure:
                return
            if host is None:
                self._host = host = self._make_host()
            if host._window is not None:
                # An unmapped window has already lost its tenure.
                host.close()
            if self._tenure is not tenure or not self._is_idle():
                return
            host.open()
            view = host._window
            if view is None or self._tenure is not tenure or not self._is_idle():
                return

            def window_lost(event):
                self._thread()
                if event.widget is view and self._tenure is tenure:
                    self.revoke(destroy=False)

            for sequence in ("<Destroy>", "<Unmap>"):
                view.bind(sequence, window_lost, add="+")
            opened = (host._window is view and self._tenure is tenure and self._is_idle())
        except tk.TclError:
            # A dead or partially opened window cannot retain admission.
            pass
        finally:
            try:
                if not opened:
                    self.revoke()
            finally:
                self._opening = False

    def revoke(self, *, destroy=True):
        self._thread()
        self._tenure = self._namespace = None
        if not destroy or self._retiring or self._host is None:
            return
        self._retiring = True
        try:
            self._host.close()
        except tk.TclError:
            # Retain the host and refuse any replacement after uncertain teardown.
            self._blocked = True
        finally:
            self._retiring = False

    def _admission_current(self, tenure):
        if self._tenure is not tenure or not self._is_idle():
            return False
        modal = self._host._modal
        grab = self._root.grab_current()
        return (self._tenure is tenure and self._is_idle()
                and (grab is None or (modal is not None and grab is modal.view)))

    def _admit(self, request):
        self._thread()
        from nayeon.memory.contracts import _identifier
        from nayeon.memory.management_owner import _AdmittedOwner
        from nayeon.memory.windows_owner_identity import (
            WindowsMemoryOwnerResultV1, WindowsMemoryOwnerStatus,
        )

        tenure = self._tenure
        if tenure is None or self.transitioning or not self.available:
            return None
        try:
            if not self._admission_current(tenure):
                raise PermissionError("Memory window unavailable")
            owner = self._resolve(request)
            if (type(owner) is not WindowsMemoryOwnerResultV1
                    or owner.status is not WindowsMemoryOwnerStatus.RESOLVED):
                raise PermissionError("Memory admission denied")
            namespace = owner.owner_namespace
            _identifier(namespace)
            if (not self._admission_current(tenure)
                    or (self._namespace is not None and namespace != self._namespace)):
                raise PermissionError("Memory tenure changed")
        except Exception:
            if self._tenure is tenure:
                self.revoke()
            return None
        self._namespace = namespace
        return _AdmittedOwner(namespace, tenure)

    def _resolve(self, request):
        from nayeon.memory.management_owner import MemoryManagementOperation

        if type(request) is MemoryManagementOperation:
            return self._ports.admit(request)
        return None


class _JournaledMemoryApplication(_MemoryApplication):
    def __init__(self, root, *, is_idle, ports):
        from nayeon.desktop_alpha.memory_local_admission import _LocalMemoryAdmission

        super().__init__(root, is_idle=is_idle, ports=ports)
        self._local = _LocalMemoryAdmission(root, clock=monotonic_ns)

    @property
    def available(self):
        self._thread()
        return not self._blocked

    def _admit(self, request):
        self._thread()
        if self._host is None or not self._host._admitting:
            return None
        return super()._admit(request)

    @staticmethod
    def _state(journal, namespace):
        from nayeon.memory.mutation_journal import decode_mutation_journal_v1

        return decode_mutation_journal_v1(journal.load(), owner_namespace=namespace)

    def _discover(self, owner, attempt, recheck):
        from nayeon.desktop_alpha.memory_local_admission import _RecoveryReview
        from nayeon.memory.management_owner import MemoryManagementOperation as Operation

        # Only authenticated journal metadata is read in discovery. Release
        # the guard before showing any dialog or waiting for further input.
        if attempt is not None and attempt.intent.owner_namespace != owner.namespace:
            raise PermissionError("Memory recovery owner changed")
        with self._ports.guard(owner.namespace, readback_only=True) as journal:
            if recheck() != owner:
                raise PermissionError("Memory recovery admission changed")
            state = self._state(journal, owner.namespace)
            if recheck() != owner:
                raise PermissionError("Memory recovery admission changed")
        intent = state if attempt is None else attempt.intent
        if intent.evidence is None:
            return None
        if state != intent:
            if state == attempt.previous:
                # No authenticated claim exists. Only the original tenure may
                # resolve an in-process lost acknowledgement in this case.
                if owner != attempt.claim_owner:
                    raise PermissionError("Memory claim tenure changed")
            elif state.audit is None or state != intent.finish(state.audit.stage):
                raise PermissionError("Memory recovery journal changed")
        audit = intent.audit
        return _RecoveryReview(owner.namespace, Operation[audit.operation.name], audit.operation_id,
                               intent.evidence.prior_revision, state)

    @contextmanager
    def guard(self, owner_namespace):
        """Bind a confirmed recovery to the exact state under the owner's guard."""
        self._thread()
        from nayeon.desktop_alpha.memory_local_admission import _RecoveryReview
        from nayeon.memory.management_owner import _Review

        host = self._host
        turn = None if host is None else host._turn
        if turn is None:
            raise PermissionError("Memory turn unavailable")
        review = turn.expected
        if type(review) is _Review and review.operation is turn.operation and not turn.recovery:
            admitted = host.admitted_owner(turn.operation)
            if admitted is None or admitted.namespace != owner_namespace:
                raise PermissionError("Memory mutation admission unavailable")
            with self._ports.guard(owner_namespace, readback_only=not turn.confirmed) as journal:
                if host.admitted_owner(turn.operation) != admitted:
                    raise PermissionError("Memory mutation admission changed")
                yield journal
            return
        if type(review) is not _RecoveryReview:
            raise PermissionError("Memory journal admission unavailable")

        def recheck():
            owner = host.admitted_reconciliation_owner(review.operation, operation_id=review.operation_id)
            if owner is None or owner.namespace != owner_namespace:
                raise PermissionError("Memory recovery admission changed")

        recheck()
        with self._ports.guard(owner_namespace, readback_only=True) as journal:
            recheck()
            if self._state(journal, owner_namespace) != review.journal_state:
                raise PermissionError("Memory recovery journal changed")
            recheck()
            yield journal


class _IsolatedJournaledMemoryApplication(_JournaledMemoryApplication):
    """Trusted composition seam for a transaction over isolated custody."""

    def __init__(self, root, *, is_idle, transaction, resolve_owner):
        from nayeon.memory.windows_memory_transaction import _WindowsMemoryTransaction

        if type(transaction) is not _WindowsMemoryTransaction:
            raise TypeError("An isolated Memory transaction is required")
        super().__init__(root, is_idle=is_idle, ports=transaction)
        self._resolve_owner = resolve_owner

    def _make_host(self):
        return self._compose_host(local_admission=self._local, journal=self, read_pending=self._discover)

    def _resolve(self, request):
        if not self._local.permits(request):
            return None
        owner = self._resolve_owner()
        return owner if self._local.permits(request) else None


class _ReleaseCandidateMemoryApplication(_JournaledMemoryApplication):
    """Fixed desktop path. No native binding is opened by app launch or navigation."""

    def __init__(self, root, *, is_idle):
        super().__init__(root, is_idle=is_idle, ports=None)
        self._access = self._root_id = self._window_id = None

    def _make_host(self):
        return self._compose_host(store=self, local_admission=self._local, journal=self,
                                  read_pending=self._discover, probe_setup=self._probe_setup,
                                  provision_setup=self._provision_setup)

    def _open_candidate(self):
        from nayeon.memory.windows_memory_transaction import _WindowsMemoryTransaction

        return _WindowsMemoryTransaction._for_production_candidate(
            self._root_id, require_current=self._require_current,
        )

    def revoke(self, *, destroy=True):
        self._thread()
        self._access = self._window_id = None
        super().revoke(destroy=destroy)

    def _require_current(self, *, effect=False, provisioning=False):
        from nayeon.desktop_alpha.memory_local_admission import _ProvisioningReview, _RecoveryReview
        from nayeon.memory.management_owner import MemoryManagementOperation as Operation
        from nayeon.memory.windows_snapshot_store import _Refused

        self._thread()
        access = self._access
        if access is None:
            raise _Refused()
        tenure, active_turn, request = access
        turn = active_turn()
        host = self._host
        root_id, window_id = self._root_id, self._window_id
        if (turn is None or host._turn is not turn or not self._admission_current(tenure)
                or not host._view_matches(turn) or not self._root.winfo_viewable()
                or self._root.winfo_id() != root_id or turn.view.winfo_id() != window_id
                or (turn.activated and host._remaining(turn) <= 0)
                or not self._local.permits(request)):
            raise _Refused()
        # A Tk result may describe a window whose tenure ended during the query.
        if (self._access is not access or self._tenure is not tenure or self._host is not host
                or host._turn is not turn or host._window is not turn.view or turn.refusal is not None
                or (self._root_id, self._window_id) != (root_id, window_id) or not self._is_idle()):
            raise _Refused()
        if effect:
            if turn.provisioning:
                confirmed = (type(request) is _ProvisioningReview and request is turn.expected
                             and turn.confirmed and turn.provision_entered)
            elif turn.recovery:
                confirmed = (type(request) is _RecoveryReview and request is turn.expected
                             and turn.recovery_confirmed)
            else:
                confirmed = (request is turn.operation and request is not Operation.INSPECT
                             and turn.confirmed)
            if not turn.activated or not confirmed or turn.provisioning != provisioning:
                raise _Refused()
        return turn, request

    def _resolve(self, request):
        from nayeon.memory.windows_owner_identity import (
            WindowsMemoryOwnerResultV1, WindowsMemoryOwnerStatus,
        )
        from nayeon.memory.windows_snapshot_store import _Refused

        if not self._local.permits(request):
            return None
        host, tenure = self._host, self._tenure
        turn = host._turn
        if turn is None or (self._ports is None and not turn.activated):
            return None
        root_id = self._root.winfo_id() if self._root_id is None else self._root_id
        window_id = turn.view.winfo_id() if self._window_id is None else self._window_id
        if (tenure is None or self._tenure is not tenure or self._host is not host
                or host._turn is not turn or host._window is not turn.view or turn.refusal is not None):
            raise _Refused()
        self._root_id, self._window_id = root_id, window_id
        self._access = access = tenure, ref(turn), request
        self._require_current()
        ports = self._ports if self._ports is not None else self._open_candidate()
        identity = ports._native.identity()
        if self._access is not access:
            raise _Refused()
        self._require_current()
        self._ports = ports
        return WindowsMemoryOwnerResultV1(WindowsMemoryOwnerStatus.RESOLVED, identity.namespace)

    def _probe_setup(self, owner):
        from nayeon.desktop_alpha.memory_local_admission import _REVIEW_PROVISIONING

        turn, request = self._require_current()
        if (not turn.activated or not turn.provisioning or request is not _REVIEW_PROVISIONING
                or turn.identity != owner):
            raise PermissionError("Memory setup admission unavailable")
        return self._ports._probe_setup(owner.namespace)

    def _provision_setup(self, owner, review):
        turn, request = self._require_current()
        if (not turn.activated or not turn.provisioning or not turn.confirmed or turn.provision_entered
                or request is not review or turn.expected is not review or turn.identity != owner
                or review.owner_namespace != owner.namespace):
            raise PermissionError("Memory setup confirmation unavailable")
        turn.provision_entered = True
        self._ports._provision_setup(owner.namespace, review.target)

    def load(self):
        turn, _ = self._require_current()
        if not turn.activated or turn.provisioning or turn.identity is None:
            raise PermissionError("Memory read admission unavailable")
        if self._ports._turn is not None:
            return self._ports.load()
        if turn.recovery:
            raise PermissionError("Memory readback requires its recovery guard")
        with self._ports.guard(turn.identity.namespace, readback_only=True):
            return self._ports.load()

    def create(self, snapshot):
        turn, _ = self._require_current(effect=True)
        if turn.recovery:
            raise PermissionError("Memory recovery permits snapshot readback")
        return self._ports.create(snapshot)

    def update(self, snapshot, *, expected_revision):
        turn, _ = self._require_current(effect=True)
        if turn.recovery:
            raise PermissionError("Memory recovery permits snapshot readback")
        return self._ports.update(snapshot, expected_revision=expected_revision)
