"""Private root-owned policy and Tk activation receipt for Local Memory.

The trusted boundary is the creator-thread Tk interpreter and its registered
widget bindings on the current desktop. Pointer and keyboard input delivered
to those bindings can include assistive technology and injected OS input.
Tk carries no proof of physical human origin. Code with access to the
interpreter or desktop can also synthesize matching event fields. Command
invocation, virtual events and distinguishable synthetic events grant nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import current_thread

from nayeon.memory.management_owner import MemoryManagementOperation as Operation
from nayeon.memory.mutation_journal import MutationJournalV1
from nayeon.memory.windows_mutation_journal import _ProvisioningTarget
from nayeon.policy.permissions import PermissionService
from nayeon.policy.service import PolicyAction, PolicyService
from nayeon.registry import Capability, ExecutionMode


@dataclass(frozen=True, slots=True, repr=False)
class _RecoveryReview:
    owner_namespace: str
    operation: Operation
    operation_id: str
    snapshot_revision: str | None
    journal_state: MutationJournalV1


@dataclass(frozen=True, slots=True, repr=False)
class _ProvisioningReview:
    owner_namespace: str
    target: _ProvisioningTarget


_DISCOVER_RECOVERY = object()
_REVIEW_PROVISIONING = object()


def _capability(suffix: str, *, confirmation: bool = False) -> Capability:
    name = f"memory.local.{suffix}"
    return Capability(name, name, ExecutionMode.LOCAL, service="memory",
                      requires_confirmation=confirmation)


_OPERATIONS = {operation: _capability(operation.value, confirmation=operation is not Operation.INSPECT)
               for operation in Operation}
_DISCOVERY = _capability("recovery.review")
_PROVISION = _capability("provision", confirmation=True)
_RECOVERY = {operation: _capability(f"recovery.readback.{operation.value}", confirmation=True)
             for operation in Operation if operation is not Operation.INSPECT}
_PRESS_NS = 5_000_000_000


class _LocalMemoryActivation:
    """One-use widget receipts owned by one creator thread and Tk root."""

    def __init__(self, root, *, clock):
        self._root = root
        self._creator = current_thread()
        self._clock = clock
        self._receipt = None

    def _thread(self):
        if current_thread() is not self._creator:
            raise RuntimeError("WRONG_THREAD")

    def consume(self, receipt, widget) -> bool:
        self._thread()
        issued = self._receipt
        if issued is None or receipt is not issued[0]:
            return False
        self._receipt = None
        return widget is issued[1]

    def bind(self, widget, activate) -> None:
        """Issue only inside a matched press/release on this enabled control."""
        self._thread()
        if widget._root() is not self._root:
            raise ValueError("Foreign Memory control")
        pressed = None

        def reset(_event):
            nonlocal pressed
            pressed = None

        def event_time(event, key):
            self._thread()
            if (event.widget is not widget or event.send_event is not False
                    or type(event.time) is not int or not 0 < event.time <= 0xffffffff
                    or not widget.winfo_viewable() or not widget.instate(("!disabled",))):
                return None
            if key is not None:
                return event.time if widget.focus_get() is widget else None
            if (type(event.x) is int and type(event.y) is int
                    and 0 <= event.x < widget.winfo_width() and 0 <= event.y < widget.winfo_height()):
                return event.time
            return None

        def start(event, key):
            nonlocal pressed
            stamp = event_time(event, key)
            now = self._clock()
            if stamp is None or type(now) is not int or now < 0:
                reset(event)
            elif pressed is None or pressed[0] != key:
                pressed = key, stamp, now
                if key is None:
                    widget.focus_set()
            return "break"

        def finish(event, key):
            pending = pressed
            reset(event)
            stamp = event_time(event, key)
            now = self._clock()
            if (pending is not None and pending[0] == key and stamp is not None
                    and ((stamp - pending[1]) & 0xffffffff) < _PRESS_NS // 1_000_000
                    and type(now) is int and 0 <= now - pending[2] < _PRESS_NS
                    and self._receipt is None):
                receipt = object()
                self._receipt = receipt, widget
                try:
                    activate(receipt)
                finally:
                    if self._receipt is not None and self._receipt[0] is receipt:
                        self._receipt = None
            return "break"

        widget.bind("<ButtonPress-1>", lambda event: start(event, None))
        widget.bind("<ButtonRelease-1>", lambda event: finish(event, None))
        for key in ("space", "Return", "KP_Enter"):
            widget.bind(f"<KeyPress-{key}>", lambda event, key=key: start(event, key))
            widget.bind(f"<KeyRelease-{key}>", lambda event, key=key: finish(event, key))
        for sequence in ("<FocusOut>", "<Unmap>", "<Destroy>"):
            widget.bind(sequence, reset, add="+")


class _LocalMemoryAdmission(_LocalMemoryActivation):
    """Local-only permissions for Memory management."""

    def __init__(self, root, *, clock):
        super().__init__(root, clock=clock)
        self._permissions = PermissionService(default_allowed=False)
        for capability in (*_OPERATIONS.values(), _DISCOVERY, _PROVISION, *_RECOVERY.values()):
            self._permissions.grant(capability.name)
        self._policy = PolicyService(self._permissions)

    def permits(self, request) -> bool:
        self._thread()
        if type(request) is Operation:
            capability = _OPERATIONS[request]
        elif request is _DISCOVER_RECOVERY:
            capability = _DISCOVERY
        elif request is _REVIEW_PROVISIONING or type(request) is _ProvisioningReview:
            capability = _PROVISION
        elif type(request) is _RecoveryReview and type(request.operation) is Operation:
            capability = _RECOVERY.get(request.operation)
        else:
            return False
        if capability is None:
            return False
        expected = PolicyAction.CONFIRM if capability.requires_confirmation else PolicyAction.ALLOW
        return self._policy.evaluate(capability).action is expected
