"""Local Tk host for the bounded Memory management owner.

The root composer supplies the owner factory and operation-specific permission
and policy admission. Admission must be synchronous, must never pump events, and
must retire its tenure on navigation or loss of ownership. Call close() on page
departure or admission loss. Keep this host for the root lifetime so an
uncertain write survives closing and reopening the window.

Journal composition requires local activation receipts for entry
and approval. The legacy command path is for journal-free synthetic hosts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from threading import current_thread
from time import monotonic_ns, time_ns
import tkinter as tk
from tkinter import ttk
from typing import Callable
from uuid import uuid4

from nayeon.desktop_alpha.memory_local_admission import (
    _DISCOVER_RECOVERY,
    _REVIEW_PROVISIONING,
    _LocalMemoryAdmission,
    _ProvisioningReview,
    _RecoveryReview,
)
from nayeon.memory.consent_draft import (
    MemoryClearConsentDraftV1,
    MemoryCorrectConsentDraftV1,
    MemoryRemoveConsentDraftV1,
    MemorySaveConsentDraftV1,
)
from nayeon.memory.contracts import (
    MAX_MEMORY_TEXT_CHARS,
    MemoryContractError,
    MemoryDraftV1,
    SourceKind,
    _time,
)
from nayeon.memory.management_owner import (
    MemoryManagementOperation as Operation,
    MemoryManagementResultV1,
    MemoryManagementStatus as Status,
    _AdmittedOwner,
    _MemoryManagementOwner,
    _Observation,
    _REVIEW_NS,
    _Review,
    _TrustedHost,
    _preview,
)
from nayeon.memory.mutation_journal import JournalBusy


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_DAYS = ("1", "7", "30", "90")
_DELETE = "Logical deletion removes records from the current snapshot. Copies may remain."
_INVALID_REVIEW = "Review unavailable. Inspect again before starting a new review."
_EXPIRED_REVIEW = "Review expired. Inspect again before starting a new review."
_RECOVERY_REQUIRED = "Write outcome uncertain. Select Review recovery readback."
_SETUP_UNAVAILABLE = "Memory setup is unavailable. Existing or uncertain custody was left in place."
_MESSAGES = {
    Status.APPLIED: "Change verified by local readback. Select Inspect / Read back to view it.",
    Status.NO_CHANGE: "Memory already matches the review. Select Inspect / Read back.",
    Status.CANCELLED: "Review cancelled. Select Inspect / Read back to start again.",
    Status.BUSY: "Memory is busy. Inspect again when ready.",
    Status.STALE: "Memory changed. Inspect again before starting a new review.",
    Status.OWNER_CHANGED: "Memory ownership changed. Inspect again.",
    Status.EXPIRED: _EXPIRED_REVIEW,
    Status.RECONCILIATION_REQUIRED: "Write outcome uncertain. Select Reconcile readback.",
    Status.PRIOR_OBSERVED: "Readback found the prior snapshot. Inspect before any new review.",
    Status.TARGET_OBSERVED: "Readback found the intended snapshot. Inspect to view it.",
}


def _utc_label(seconds: int) -> str:
    return f"{_EPOCH + timedelta(seconds=seconds):%Y-%m-%d %H:%M:%S} UTC ({seconds})"


def _quoted(text: str) -> str:
    readable = json.dumps(text, ensure_ascii=False)
    exact = json.dumps(text, ensure_ascii=True)
    if readable == exact:
        return readable
    # A lossless spelling makes even invisible or font-dependent characters
    # distinguishable. The readable line is still subject to Tk readback.
    return f"{readable}\nExact JSON spelling: {exact}"


def _record_text(record) -> str:
    return (f"Record {record.record_id}\nRevision {record.revision}\n"
            f"Expires {_utc_label(record.expires_at_utc)}\nText {_quoted(record.text)}")


def _review_text(preview: _Review | _RecoveryReview | _ProvisioningReview) -> str:
    if type(preview) is _ProvisioningReview:
        return ("Set up Local Memory for this Windows account\n\n"
                f"Owner {preview.owner_namespace}\n\n"
                "Create a protected commitment key and an empty mutation journal "
                "in this account's LocalAppData. A separate review is required to save any record.")
    if type(preview) is _RecoveryReview:
        return (f"Read back an uncertain {preview.operation.value} operation\n\n"
                f"Operation ID {preview.operation_id}\nOwner {preview.owner_namespace}\n"
                f"Prior snapshot revision {preview.snapshot_revision or 'absent'}\n\n"
                "Read the current snapshot and record the verified outcome if it matches. "
                "Memory records will stay as they are.")
    parts = [
        f"{preview.operation.value.capitalize()} Memory",
        f"Owner {preview.owner_namespace}\n"
        f"Snapshot revision {preview.snapshot_revision or 'absent'}",
        f"Affected records ({len(preview.affected_records)})",
    ]
    parts.extend(_record_text(record) for record in preview.affected_records)
    if preview.proposed_text is not None:
        if preview.proposed_record_id is not None:
            parts.append(f"New record {preview.proposed_record_id}\n"
                         f"Captured {_utc_label(preview.captured_at_utc)}")
        parts.append(f"Proposed text {_quoted(preview.proposed_text)}\n"
                     f"Proposed expiry {_utc_label(preview.expires_at_utc)}")
    if preview.operation in (Operation.REMOVE, Operation.CLEAR):
        parts.append(_DELETE)
    return "\n\n".join(parts)


def _text_panel(parent, *, height):
    text = tk.Text(parent, height=height, width=64, wrap="char", state="disabled",
                   padx=8, pady=6, exportselection=False)
    scrollbar = ttk.Scrollbar(parent, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=scrollbar.set)
    return text, scrollbar


def _display(widget: tk.Text, text: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    widget.configure(state="disabled")
    widget.edit_modified(False)
    widget.yview_moveto(0.0)
    if widget.get("1.0", "end-1c") != text:
        raise tk.TclError("Memory text did not round-trip through Tk")


class _Window(tk.Toplevel):
    def build(self, host: MemoryManagementHost) -> None:
        self.inspection: MemoryManagementResultV1 | None = None
        self.clear_on_map = False
        self.title("Nayeon | Local Memory")
        self.minsize(670, 495)
        self.geometry("800x610")
        self.protocol("WM_DELETE_WINDOW", host.close)
        self.bind("<Destroy>", lambda event: host._window_lost(self, event, destroyed=True), add="+")
        self.bind("<Unmap>", lambda event: host._window_lost(self, event, destroyed=False), add="+")
        self.bind("<Map>", lambda event: host._window_mapped(self, event), add="+")

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        ttk.Label(body, text="Local Memory changes only through explicit review.").grid(
            row=0, columnspan=2, sticky="w")
        ttk.Label(body, text="Select a record to read its full text.").grid(
            row=1, columnspan=2, sticky="w", pady=(8, 0))
        self.records = tk.Listbox(body, height=5, exportselection=False)
        list_scroll = ttk.Scrollbar(body, orient="vertical", command=self.records.yview)
        self.records.configure(yscrollcommand=list_scroll.set)
        self.records.grid(row=2, column=0, sticky="nsew")
        list_scroll.grid(row=2, column=1, sticky="ns")
        self.detail, detail_scroll = _text_panel(body, height=6)
        self.detail.grid(row=3, column=0, sticky="nsew", pady=(4, 8))
        detail_scroll.grid(row=3, column=1, sticky="ns", pady=(4, 8))
        self.records.bind("<<ListboxSelect>>", lambda _event: host._show_selection(self))

        ttk.Label(body, text="Memory text to save or use as a correction").grid(
            row=4, columnspan=2, sticky="w")
        bounded_entry = self.register(lambda value: len(value) <= MAX_MEMORY_TEXT_CHARS)
        self.entry = ttk.Entry(body, validate="key", validatecommand=(bounded_entry, "%P"))
        self.entry.grid(row=5, columnspan=2, sticky="ew")
        retention = ttk.Frame(body)
        retention.grid(row=6, columnspan=2, sticky="w", pady=6)
        ttk.Label(retention, text="Keep a new record for").pack(side="left")
        self.days = ttk.Combobox(retention, values=_DAYS, state="readonly", width=4)
        self.days.set("7")
        self.days.pack(side="left", padx=5)
        ttk.Label(retention, text="days. Corrections keep the existing expiry.").pack(side="left")

        actions = ttk.Frame(body)
        actions.grid(row=7, columnspan=2, sticky="w")
        self.inspect_button = ttk.Button(actions, text="Inspect / Read back")
        host._bind_action(self, self.inspect_button, Operation.INSPECT)
        self.inspect_button.pack(side="left", padx=(0, 5))
        self.review_buttons = {}
        for operation in (Operation.SAVE, Operation.CORRECT, Operation.REMOVE, Operation.CLEAR):
            button = ttk.Button(actions, text=f"Review {operation.value}")
            host._bind_action(self, button, operation)
            button.pack(side="left", padx=(0, 5))
            self.review_buttons[operation] = button
        custody_actions = ttk.Frame(body)
        custody_actions.grid(row=8, columnspan=2, sticky="w", pady=(6, 0))
        self.reconcile_button = ttk.Button(custody_actions, text="Review recovery readback" if host._local
                                           else "Reconcile readback")
        host._bind_action(self, self.reconcile_button, Operation.INSPECT, reconcile=True)
        self.reconcile_button.pack(side="left")
        if host._probe_setup is not None:
            self.setup_button = ttk.Button(custody_actions, text="Review Memory setup")
            host._bind_action(self, self.setup_button, Operation.INSPECT, provisioning=True)
            self.setup_button.pack(side="left", padx=5)
        self.status = ttk.Label(body, text="Select Inspect / Read back to begin.", wraplength=620)
        self.status.grid(row=9, columnspan=2, sticky="w", pady=(6, 0))

    def form(self) -> tuple:
        return (self.records.get(0, "end"), self.records.curselection(),
                self.detail.get("1.0", "end-1c"), self.entry.get(), self.days.get())


@dataclass(slots=True, weakref_slot=True, repr=False)
class _Turn:
    view: _Window
    operation: Operation
    identity: _AdmittedOwner | None = None
    inspection: MemoryManagementResultV1 | None = None
    expected: _Review | _RecoveryReview | _ProvisioningReview | None = None
    form: tuple | None = None
    started_ns: int = 0
    refusal: str | None = None
    review_ready: bool = False
    activated: bool = False
    recovery: bool = False
    recovery_confirmed: bool = False
    provisioning: bool = False
    confirmed: bool = False
    provision_entered: bool = False


@dataclass(slots=True, repr=False)
class _Modal:
    turn: _Turn
    view: tk.Toplevel
    signal: tk.BooleanVar
    preview: _Review | _RecoveryReview | _ProvisioningReview
    display: str
    text: tk.Text
    scrollbar: ttk.Scrollbar
    confirm: ttk.Button
    cancel: ttk.Button
    signature: tuple = ()
    choice: bool | None = None
    selecting: bool = False

    @property
    def widgets(self):
        return (self.text, self.scrollbar, self.confirm, self.cancel)

    def presentation(self) -> tuple:
        # Capture the layout and visible-control configuration as well as text.
        # Scroll position and button hover/focus may change during real review.
        # Read the same option values as Tcl strings. Evaluating a callback can
        # change a Tcl object's internal type and hence Tkinter's Python value.
        children = tuple(self.view.winfo_children())
        settings = self.view.tk.call("apply", (
            ("dialog", "text", "widgets"),
            """
            set settings [list [wm title $dialog]]
            foreach widget $widgets {
                lappend settings [$widget configure] [grid info $widget]
            }
            lappend settings [$text tag names] [$text tag configure sel]
            lappend settings [font actual [$text cget -font] -displayof $text]
            return [format "%s\\n" $settings]
            """,
        ), self.view._w, self.text._w, tuple(widget._w for widget in self.widgets))
        return children, settings


class MemoryManagementHost:
    """Own one injected management owner and at most one Tk management window."""

    def __init__(
        self, root: tk.Tk, *,
        owner_factory: Callable[[_TrustedHost], _MemoryManagementOwner],
        admission: Callable[..., _AdmittedOwner | None],
        monotonic_clock: Callable[[], int] = monotonic_ns,
        utc_seconds: Callable[[], int] = lambda: time_ns() // 1_000_000_000,
        local_admission=None, read_pending=None, probe_setup=None, provision_setup=None,
    ) -> None:
        if type(root) is not tk.Tk:
            raise TypeError("A Tk root is required")
        try:
            root.tk.eval("")  # Tcl apartment check with no event dispatch.
        except RuntimeError:
            raise RuntimeError("WRONG_THREAD") from None
        self._creator = current_thread()
        self._root = root
        self._admission = admission
        self._local = local_admission
        self._read_pending = read_pending
        self._probe_setup, self._provision_setup = probe_setup, provision_setup
        self._clock = monotonic_clock
        self._utc_seconds = utc_seconds
        self._window: _Window | None = None
        self._inspection_owner: _AdmittedOwner | None = None
        self._turn: _Turn | None = None
        self._modal: _Modal | None = None
        self._opening = self._admitting = self._uncertain = False
        self._owner = owner_factory(self)
        if (type(self._owner) is not _MemoryManagementOwner
                or self._owner._host is not self or self._owner._thread is not self._creator):
            raise TypeError("A creator-thread owner bound to this host is required")
        if not ((self._owner._journal is None and self._local is None and self._read_pending is None)
                or (self._owner._journal is not None and type(self._local) is _LocalMemoryAdmission
                    and callable(self._read_pending))):
            raise TypeError("Journaled Memory requires qualified activation and recovery")
        if not ((probe_setup is None and provision_setup is None)
                or (self._local is not None and callable(probe_setup) and callable(provision_setup))):
            raise TypeError("Memory setup requires journaled local review")

    def _thread(self) -> None:
        if current_thread() is not self._creator:
            raise RuntimeError("WRONG_THREAD")

    def open(self) -> None:
        """Open on explicit navigation. Each opening requires a fresh inspect."""
        self._thread()
        if self._turn is not None:
            self._revoke(self._turn)
            return
        if self._opening or self._window is not None:
            return
        self._opening = True
        view = _Window.__new__(_Window)
        try:
            tk.Toplevel.__init__(view, self._root)
            self._window = view
            view.build(self)
            self._sync_buttons(view)
            if self._uncertain:
                view.status.configure(text=self._uncertain_message())
        except Exception:
            self._window = None
            if "_w" in vars(view):
                self._destroy(view)
            raise
        finally:
            self._opening = False

    @staticmethod
    def _destroy(view: tk.Toplevel) -> None:
        # A parent may already have cascaded destruction through this child.
        try:
            if view.winfo_exists():
                view.destroy()
        except tk.TclError:
            if view.tk.call("info", "commands", view._w):
                raise

    def close(self) -> None:
        self._thread()
        view, self._window = self._window, None
        if self._turn is not None:
            self._revoke(self._turn)
        self._inspection_owner = None
        if view is not None:
            view.inspection = None
            self._destroy(view)

    def _window_lost(self, view, event, *, destroyed):
        self._thread()
        if event.widget is view and self._window is view:
            if destroyed:
                self._window = None
            self._inspection_owner = view.inspection = None
            if self._turn is not None:
                self._revoke(self._turn)
            if not destroyed:
                view.clear_on_map = True

    def _window_mapped(self, view, event):
        self._thread()
        if event.widget is view and self._window is view and view.clear_on_map:
            view.clear_on_map = False
            try:
                self._publish_inspection(view, None)
                view.entry.delete(0, "end")
                view.status.configure(text=self._uncertain_message() if self._uncertain
                                      else "Select Inspect / Read back to begin.")
            except tk.TclError:
                self.close()

    def _current(self, view: _Window) -> bool:
        if self._window is not view:
            return False
        try:
            return bool(view.winfo_viewable()) and self._window is view
        except tk.TclError:
            return False

    def _revoke(self, turn: _Turn, reason: str = _INVALID_REVIEW) -> None:
        if turn.refusal is None:
            turn.refusal = reason
        modal = self._modal
        if modal is not None and modal.turn is turn:
            modal.signal.set(True)

    def admitted_owner(self, operation: Operation) -> _AdmittedOwner | None:
        self._thread()
        turn = self._turn
        if turn is None or turn.operation is not operation or turn.refusal is not None:
            return None
        if self._local is not None:
            if not turn.activated or turn.provisioning:
                return None
            if turn.recovery:
                if not turn.recovery_confirmed or type(turn.expected) is not _RecoveryReview:
                    return None
                return self._admitted(turn, turn.expected)
            if operation is not Operation.INSPECT:
                preview = turn.expected
                if (type(preview) is not _Review or preview.operation is not operation
                        or turn.inspection is None or turn.identity is None
                        or preview.snapshot_revision != turn.inspection.snapshot_revision
                        or preview.owner_namespace != turn.identity.namespace):
                    return None
        return self._admitted(turn, operation)

    def admitted_reconciliation_owner(self, operation: Operation, *,
                                      operation_id: str) -> _AdmittedOwner | None:
        self._thread()
        turn = self._turn
        if turn is None or not turn.recovery_confirmed:
            return None
        review = turn.expected
        if (type(review) is not _RecoveryReview or review.operation is not operation
                or type(operation_id) is not str or review.operation_id != operation_id):
            self._revoke(turn)
            return None
        return self.admitted_owner(Operation.INSPECT)

    def _admitted(self, turn: _Turn, request) -> _AdmittedOwner | None:
        if self._admitting:
            self._revoke(turn)
            return None
        self._admitting = True
        try:
            if not self._view_matches(turn):
                self._revoke(turn)
                return None
            if turn.activated and self._remaining(turn) <= 0:
                self._revoke(turn, _EXPIRED_REVIEW)
                return None
            owner = self._admission(request)
        except Exception:  # Trusted port exceptions cannot convey admission.
            self._revoke(turn)
            return None
        finally:
            self._admitting = False
        if type(owner) is not _AdmittedOwner or type(owner.tenure) is not object:
            self._revoke(turn, "Memory access unavailable. Inspect again after admission is restored.")
            return None
        if turn.identity is not None and owner != turn.identity:
            self._revoke(turn, _MESSAGES[Status.OWNER_CHANGED])
            return None
        if not self._view_matches(turn):
            self._revoke(turn)
            return None
        if turn.activated and self._remaining(turn) <= 0:
            self._revoke(turn, _EXPIRED_REVIEW)
            return None
        turn.identity = _AdmittedOwner(owner.namespace, owner.tenure)
        return turn.identity

    def _view_matches(self, turn: _Turn) -> bool:
        return (self._turn is turn and turn.refusal is None and self._current(turn.view)
                and (turn.form is None or (turn.view.inspection is turn.inspection
                                           and turn.view.form() == turn.form))
                and turn.refusal is None)

    def _sync_buttons(self, view: _Window) -> None:
        state = "normal" if view.inspection is not None and not self._uncertain else "disabled"
        for button in view.review_buttons.values():
            button.configure(state=state)
        view.reconcile_button.configure(state="normal" if self._local or self._uncertain else "disabled")

    def _uncertain_message(self):
        return _RECOVERY_REQUIRED if self._local else _MESSAGES[Status.RECONCILIATION_REQUIRED]

    def _publish_inspection(self, view: _Window, result: MemoryManagementResultV1 | None) -> None:
        view.inspection = result
        view.records.delete(0, "end")
        _display(view.detail, "")
        if result is not None:
            for record in result.snapshot.records:
                view.records.insert("end", f"{record.record_id}   Revision {record.revision}")
        self._sync_buttons(view)

    def _show_selection(self, view: _Window) -> None:
        self._thread()
        if not self._current(view):
            return
        if self._turn is not None:
            self._revoke(self._turn)
            return
        selected = view.records.curselection()
        inspected = view.inspection
        records = inspected.snapshot.records if inspected else ()
        record = records[selected[0]] if selected and selected[0] < len(records) else None
        turn = self._turn = _Turn(view, Operation.INSPECT, identity=self._inspection_owner)
        try:
            if record is None:
                _display(view.detail, "")
            elif turn.identity is not None and self._admitted(turn, Operation.INSPECT) is not None:
                _display(view.detail, _record_text(record))
            else:
                self._inspection_owner = None
                self._publish_inspection(view, None)
                view.status.configure(text=turn.refusal or _INVALID_REVIEW)
        except tk.TclError:
            self.close()
        finally:
            self._turn = None

    def _bind_action(self, view, widget, operation, *, reconcile=False, provisioning=False):
        if self._local is None:
            widget.configure(command=lambda: self._run(view, operation, reconcile=reconcile))
        else:
            self._local.bind(widget, lambda receipt: self._run(view, operation, reconcile=reconcile,
                                                               provisioning=provisioning, receipt=receipt))

    def _run(self, view: _Window, operation: Operation, *, reconcile: bool = False,
             provisioning: bool = False, receipt=None) -> None:
        self._thread()
        if self._window is not view:
            return
        if self._turn is not None:
            self._revoke(self._turn)
            return
        if (self._opening or type(operation) is not Operation or not self._current(view)
                or ((reconcile or provisioning) and operation is not Operation.INSPECT)
                or (provisioning and (reconcile or self._probe_setup is None))):
            return
        if self._local is not None:
            if provisioning:
                button = view.setup_button
            elif reconcile:
                button = view.reconcile_button
            elif operation is Operation.INSPECT:
                button = view.inspect_button
            else:
                button = view.review_buttons[operation]
            if not self._local.consume(receipt, button):
                return
        turn = self._turn = _Turn(view, operation, activated=self._local is not None,
                                  recovery=reconcile, provisioning=provisioning)
        prior_identity = self._inspection_owner
        try:
            if turn.activated:
                turn.started_ns = self._clock()
            if provisioning:
                result = self._setup(turn)
            elif reconcile:
                result = self._owner.reconcile() if self._local is None else self._recover(turn)
            elif operation is Operation.INSPECT:
                result = self._owner.inspect()
            else:
                result = self._mutation(turn)
            if result.status is Status.RECONCILIATION_REQUIRED:
                self._uncertain = True
            elif result.status in (Status.PRIOR_OBSERVED, Status.TARGET_OBSERVED):
                self._uncertain = False
            if not self._current(view):
                return
            inspected = result.status is Status.INSPECTED and turn.refusal is None
            self._inspection_owner = turn.identity if inspected else None
            self._publish_inspection(view, result if inspected else None)
            if (result.status is Status.APPLIED or result.status is Status.OWNER_CHANGED
                    or turn.refusal == _MESSAGES[Status.OWNER_CHANGED]
                    or (inspected and prior_identity is not None and turn.identity != prior_identity)):
                view.entry.delete(0, "end")
            if inspected:
                message = f"Read {len(result.snapshot.records)} local records."
            elif provisioning and result.status is Status.APPLIED:
                message = "Local Memory setup verified. Select Inspect / Read back to begin."
            elif result.status is Status.RECONCILIATION_REQUIRED:
                message = self._uncertain_message()
            elif (not reconcile and not provisioning and operation is Operation.INSPECT
                    and result.status is Status.REFUSED and self._probe_setup is not None
                    and turn.refusal is None):
                message = "Memory inspection unavailable. Select Review Memory setup to check custody."
            elif reconcile and result.status is Status.BUSY:
                message = ("Memory is busy. Select Review recovery readback when ready."
                           if self._local else "Memory is busy. Select Reconcile readback when ready.")
            else:
                message = _MESSAGES.get(result.status, _INVALID_REVIEW)
                if result.status in (Status.CANCELLED, Status.REFUSED) and turn.refusal:
                    message = turn.refusal
            view.status.configure(text=message)
        except MemoryContractError:
            if self._current(view):
                view.status.configure(
                    text="Use valid Memory text and select one record for correct or remove.")
        except tk.TclError:
            self.close()
        finally:
            self._turn = None

    def _setup(self, turn: _Turn) -> MemoryManagementResultV1:
        if self._uncertain or self._owner._journal_attempt is not None:
            self._revoke(turn, _RECOVERY_REQUIRED)
            return MemoryManagementResultV1(Status.REFUSED)
        turn.inspection, turn.form = turn.view.inspection, turn.view.form()
        owner = self._admitted(turn, _REVIEW_PROVISIONING)
        if owner is None:
            return MemoryManagementResultV1(Status.REFUSED)
        try:
            target = self._probe_setup(owner)
        except JournalBusy:
            return MemoryManagementResultV1(Status.BUSY)
        except Exception:
            self._revoke(turn, _SETUP_UNAVAILABLE)
            return MemoryManagementResultV1(Status.REFUSED)
        if target is None:
            self._revoke(turn, "Local Memory is already set up. Select Inspect / Read back.")
            return MemoryManagementResultV1(Status.REFUSED)
        review = turn.expected = _ProvisioningReview(owner.namespace, target)
        if self._admitted(turn, review) != owner or not self._review_dialog(turn, review):
            return MemoryManagementResultV1(Status.CANCELLED)
        turn.confirmed = True
        if self._admitted(turn, review) != owner:
            return MemoryManagementResultV1(Status.REFUSED)
        try:
            self._provision_setup(owner, review)
        except Exception:
            self._revoke(turn, "Memory setup could not be verified. Review Memory setup to check custody.")
            return MemoryManagementResultV1(Status.REFUSED)
        if self._admitted(turn, review) != owner:
            return MemoryManagementResultV1(Status.REFUSED)
        return MemoryManagementResultV1(Status.APPLIED)

    def _recover(self, turn: _Turn) -> MemoryManagementResultV1:
        turn.inspection, turn.form = turn.view.inspection, turn.view.form()

        def admitted():
            return self._admitted(turn, _DISCOVER_RECOVERY)

        owner = admitted()
        if owner is None:
            return MemoryManagementResultV1(Status.REFUSED)
        try:
            review = self._read_pending(owner, self._owner._journal_attempt, admitted)
        except JournalBusy:
            return MemoryManagementResultV1(Status.BUSY)
        except Exception:
            self._revoke(turn, "Recovery information is unavailable.")
            return MemoryManagementResultV1(Status.REFUSED)
        if review is None:
            self._uncertain = False
            self._revoke(turn, "No pending change is available for recovery readback.")
            return MemoryManagementResultV1(Status.REFUSED)
        self._uncertain = True
        turn.expected = review
        if self._admitted(turn, review) is None or not self._review_dialog(turn, review):
            return MemoryManagementResultV1(Status.CANCELLED)
        turn.recovery_confirmed = True
        return self._owner.reconcile()

    def _mutation(self, turn: _Turn) -> MemoryManagementResultV1:
        view = turn.view
        inspected = turn.inspection = view.inspection
        turn.identity = self._inspection_owner
        if inspected is None or turn.identity is None:
            return MemoryManagementResultV1(Status.REFUSED)
        turn.form = view.form()
        rows, selected, detail, text, days = turn.form
        snapshot = inspected.snapshot
        if rows != tuple(f"{record.record_id}   Revision {record.revision}"
                         for record in snapshot.records):
            return MemoryManagementResultV1(Status.STALE)
        owner_namespace = snapshot.owner_namespace
        if turn.operation is Operation.SAVE:
            if days not in _DAYS:
                raise MemoryContractError("Invalid retention")
            captured = self._utc_seconds()
            _time(captured)
            draft = MemorySaveConsentDraftV1(
                owner_namespace=owner_namespace, candidate_id=uuid4().hex,
                candidate=MemoryDraftV1(owner_namespace, text, SourceKind.EXPLICIT_USER,
                                        "human-save", captured, captured + int(days) * 86400))
        elif turn.operation is Operation.CLEAR:
            draft = MemoryClearConsentDraftV1(owner_namespace=owner_namespace)
        else:
            if len(selected) != 1:
                raise MemoryContractError("Select one Memory record")
            record = snapshot.records[selected[0]]
            if detail != _record_text(record):
                return MemoryManagementResultV1(Status.STALE)
            fields = dict(owner_namespace=owner_namespace, record_id=record.record_id,
                          expected_revision=record.revision)
            if turn.operation is Operation.CORRECT:
                draft = MemoryCorrectConsentDraftV1(text=text, **fields)
            else:
                draft = MemoryRemoveConsentDraftV1(**fields)
        prior = _Observation(turn.identity, snapshot, inspected.snapshot_revision)
        turn.expected = _preview(prior, draft)
        if not turn.activated:
            turn.started_ns = self._clock()
        result = self._owner.prepare(draft, expected_snapshot_revision=inspected.snapshot_revision)
        if result.status is not Status.PREPARED:
            return result
        if turn.refusal is not None:
            return self._owner.cancel(result.session)
        turn.review_ready = True
        return self._owner.review(result.session)

    def review(self, preview: _Review, *, confirm: Callable[[], None],
               cancel: Callable[[], None]) -> None:
        """Implement the owner's synchronous trusted-review port."""
        self._thread()
        turn = self._turn
        if turn is None:
            return
        if (not turn.review_ready or self._modal is not None
                or type(preview) is not _Review or preview != turn.expected):
            self._revoke(turn)
            return
        turn.review_ready = False
        if self._review_dialog(turn, preview):
            turn.confirmed = True
            confirm()
        else:
            cancel()

    def _review_admission(self, turn):
        if turn.recovery or turn.provisioning:
            return self._admitted(turn, turn.expected)
        return self.admitted_owner(turn.operation)

    def _review_dialog(self, turn, preview) -> bool:
        if turn.refusal is not None or not self._current(turn.view):
            return False
        if turn.view.grab_current() is not None:
            self._revoke(turn, "Another dialog is active. Close it before starting a new review.")
            return False
        dialog = tk.Toplevel.__new__(tk.Toplevel)
        chosen = False
        timer = None
        try:
            tk.Toplevel.__init__(dialog, turn.view)
            modal = self._build_modal(turn, dialog, preview)
            self._modal = modal
            remaining = self._remaining(turn)
            if remaining <= 0:
                self._revoke(turn, _EXPIRED_REVIEW)
            else:
                timer = self._root.after((remaining + 999_999) // 1_000_000,
                                         lambda: self._timeout(modal))
                dialog.deiconify()
                dialog.grab_set()
                modal.cancel.focus_set()
                if not modal.signal.get():
                    # _MemoryManagementOwner consumes its callback before this
                    # call returns. This is the only nested event loop here.
                    dialog.wait_variable(modal.signal)
                chosen = modal.choice is True and self._matches(modal)
        except (tk.TclError, UnicodeError):
            self._revoke(turn)
        finally:
            self._modal = None
            try:
                if timer is not None:
                    self._root.after_cancel(timer)
            finally:
                if "_w" in vars(dialog):
                    self._destroy(dialog)
        # Teardown may dispatch Destroy bindings. Recheck view and admission
        # after the modal's Tk commands have been retired and before granting.
        if chosen and self._review_admission(turn) is not None and self._view_matches(turn):
            if self._remaining(turn) > 0 and turn.refusal is None:
                return True
            self._revoke(turn, _EXPIRED_REVIEW)
        return False

    def _build_modal(self, turn: _Turn, dialog: tk.Toplevel,
                     preview: _Review | _RecoveryReview | _ProvisioningReview) -> _Modal:
        dialog.withdraw()
        dialog.transient(turn.view)
        if turn.provisioning:
            action = "Memory setup"
        else:
            action = "recovery readback" if turn.recovery else preview.operation.value
        dialog.title(f"Review {action} | Local Memory")
        dialog.minsize(550, 300)
        dialog.geometry("780x540")
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        text, scrollbar = _text_panel(dialog, height=20)
        text.grid(row=0, column=0, columnspan=2, sticky="nsew", padx=(12, 0), pady=12)
        scrollbar.grid(row=0, column=2, sticky="ns", padx=(0, 12), pady=12)
        confirm = ttk.Button(dialog, text=f"Confirm {action}")
        cancel = ttk.Button(dialog, text="Cancel review")
        confirm.grid(row=1, column=0, sticky="e", padx=6, pady=(0, 12))
        cancel.grid(row=1, column=1, sticky="e", padx=(0, 12), pady=(0, 12))
        modal = _Modal(turn, dialog, tk.BooleanVar(dialog, value=False), preview,
                       _review_text(preview), text, scrollbar, confirm, cancel)
        _display(text, modal.display)
        if self._local is None:
            confirm.configure(command=lambda: self._select(modal, True))
        else:
            self._local.bind(confirm, lambda receipt: self._select(modal, True, receipt=receipt))
        cancel.configure(command=lambda: self._select(modal, False))
        dialog.protocol("WM_DELETE_WINDOW", lambda: self._select(modal, False))
        for sequence in ("<Destroy>", "<Unmap>"):
            dialog.bind(sequence, lambda event: self._modal_lost(modal, event), add="+")
        modal.signature = modal.presentation()
        return modal

    def _remaining(self, turn: _Turn) -> int:
        now = self._clock()
        if type(now) is not int or type(turn.started_ns) is not int or turn.started_ns < 0:
            return 0
        elapsed = now - turn.started_ns
        return _REVIEW_NS - elapsed if 0 <= elapsed < _REVIEW_NS else 0

    def _timeout(self, modal: _Modal) -> None:
        self._thread()
        if self._modal is modal:
            self._revoke(modal.turn, _EXPIRED_REVIEW)

    def _modal_lost(self, modal: _Modal, event: tk.Event) -> None:
        self._thread()
        if self._modal is modal and (event.widget is modal.view or event.widget in modal.widgets):
            self._revoke(modal.turn)

    def _matches(self, modal: _Modal) -> bool:
        turn = modal.turn
        if self._modal is not modal or turn.refusal is not None:
            return False
        if self._remaining(turn) <= 0:
            self._revoke(turn, _EXPIRED_REVIEW)
            return False
        if (self._review_admission(turn) is None or modal.preview != turn.expected
                or not modal.view.winfo_viewable() or modal.view.grab_current() is not modal.view
                or not all(widget.winfo_viewable() for widget in modal.widgets)
                or not modal.confirm.instate(("!disabled",))
                or not modal.cancel.instate(("!disabled",))
                or modal.text.winfo_width() < 180 or modal.text.winfo_height() < 48
                or modal.text.edit_modified() or modal.text.get("1.0", "end-1c") != modal.display
                or modal.text.dump("1.0", "end", image=True, window=True)
                or modal.presentation() != modal.signature
                or self._modal is not modal or not self._view_matches(turn)):
            self._revoke(turn)
            return False
        return True

    def _select(self, modal: _Modal, confirm: bool, *, receipt=None) -> None:
        self._thread()
        if self._modal is not modal or modal.turn.refusal is not None:
            return
        if confirm and self._local is not None and not self._local.consume(receipt, modal.confirm):
            return
        if modal.selecting or modal.choice is not None:
            self._revoke(modal.turn)
            return
        modal.selecting = True
        try:
            if not confirm or self._matches(modal):
                modal.choice = confirm
                modal.signal.set(True)
        except tk.TclError:
            self._revoke(modal.turn)
        finally:
            modal.selecting = False
