"""Root-owned Memory review for one local Conversation submission."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from threading import current_thread
from time import monotonic_ns, time_ns
import tkinter as tk
from tkinter import ttk
from weakref import ref

from nayeon.desktop_alpha.conversation_session import validate_offline_text
from nayeon.desktop_alpha.memory_local_admission import _LocalMemoryActivation, _capability
from nayeon.memory.conversation_context import _ConversationMemoryRefused, _SnapshotRead
from nayeon.memory.contracts import _text, _time
from nayeon.policy.permissions import PermissionService
from nayeon.policy.service import PolicyAction, PolicyService


_READ = _capability("conversation.retrieve")
_USE = _capability("conversation.use", confirmation=True)
_REVIEW_NS = 30_000_000_000
_REFUSED = "Memory review unavailable. Review Memory again."


def _draft_digest(draft):
    validate_offline_text(draft)
    _text(draft)
    return sha256(draft.encode("utf-8")).digest()


def _review_text(draft, context):
    return (
        "Recipient: this offline Conversation session only.\n"
        "Use: one local save with the draft and untrusted Memory excerpts below.\n"
        "No AI model or provider receives this context.\n\n"
        f"Draft\n{draft}\n\n"
        + "\n\n".join(f"Memory excerpt {index}\n{text}"
                       for index, text in enumerate(context.texts, 1))
    )


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _Target:
    session: object
    root: object
    authority: object
    snapshot: object
    window_ids: tuple[int, int]


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _Review:
    target: _Target
    proof: tuple
    context: object
    draft_digest: bytes
    started: int
    observed_utc: int
    serial: int


@dataclass(slots=True, eq=False, repr=False)
class _Panel:
    app: object
    pane: object
    token: object
    generation: int
    status: object = None
    frame: object = None
    text: object = None
    review: _Review | None = None
    expiry: str | None = None


class _ConversationMemory:
    """Private isolated composition. The custody interface only opens a read."""

    def __init__(self, root, *, custody, clock=monotonic_ns,
                 utc_seconds=lambda: time_ns() // 1_000_000_000):
        self._creator = current_thread()
        self._root = root
        self._custody = custody
        self._clock, self._utc_seconds = clock, utc_seconds
        self._activation = _LocalMemoryActivation(root, clock=clock)
        self._permissions = PermissionService(default_allowed=False)
        self._permissions.grant(_READ.name)
        self._permissions.grant(_USE.name)
        self._policy = PolicyService(self._permissions)
        self._panel = self._submitting = self._executing = None
        self._serial = 0
        self._busy = self._retiring = self._blocked = False
        root.bind("<Unmap>", self._root_unmapped, add="+")

    def _root_unmapped(self, event):
        if event.widget is self._root:
            self.revoke()

    def _thread(self):
        if current_thread() is not self._creator:
            raise RuntimeError("WRONG_THREAD")

    def attach(self, app, pane, token, generation):
        self._thread()
        if self._panel is not None or self._blocked:
            return
        panel = _Panel(ref(app), pane, token, generation)
        self._panel = panel
        row = ttk.Frame(pane)
        row.pack(fill="x", before=pane.request_review_button.master)
        retrieve = ttk.Button(row, name="retrieve_memory", text="Review Memory for this draft")
        retrieve.pack(side="left")
        panel.status = ttk.Label(row, wraplength=430)
        panel.status.pack(side="left", padx=8)
        self._activation.bind(retrieve, lambda receipt:
                              self._activate(panel, retrieve, receipt, None))

        trace = None

        def lost(event):
            nonlocal trace
            if event.widget is pane:
                destroyed = event.type == tk.EventType.Destroy
                self.revoke(pane, clear_ui=not destroyed)
                if destroyed and trace is not None:
                    # A StringVar owns its Tcl command separately from the pane.
                    draft.trace_remove("write", trace)
                    trace = None

        for sequence in ("<Unmap>", "<Destroy>"):
            pane.bind(sequence, lost, add="+")
        # A trace observes edits restored to the same text before Confirm.
        draft = pane._memory_draft = tk.StringVar(master=pane, value=pane.entry.get())
        pane.entry.configure(textvariable=draft)
        trace = draft.trace_add("write", lambda *_: self.revoke(pane))

    def _discard(self, panel, *, clear_ui):
        expiry, panel.expiry = panel.expiry, None
        frame, panel.frame = panel.frame, None
        text = panel.text
        panel.review = panel.text = None
        if not clear_ui or self._retiring:
            return
        self._retiring = True
        try:
            if expiry is not None:
                try:
                    self._root.after_cancel(expiry)
                except tk.TclError:
                    self._blocked = True
            if frame is not None:
                try:
                    frame.destroy()
                except tk.TclError:
                    self._blocked = True
                    if text is not None:
                        try:
                            text.configure(state="normal")
                            text.delete("1.0", "end")
                            text.configure(state="disabled")
                        except tk.TclError:
                            pass
                    try:
                        frame.pack_forget()
                    except tk.TclError:
                        pass
        finally:
            self._retiring = False

    def revoke(self, pane=None, *, clear_ui=True, detach=False):
        self._thread()
        panel = self._panel
        if panel is None or (pane is not None and panel.pane is not pane):
            return
        self._serial += 1
        self._submitting = self._executing = None
        if detach:
            self._panel = None
        self._discard(panel, clear_ui=clear_ui)

    def _base(self, panel, serial, capability):
        self._thread()
        expected = PolicyAction.ALLOW if capability is _READ else PolicyAction.CONFIRM
        if (not self._busy or self._blocked or self._panel is not panel or self._serial != serial
                or self._policy.evaluate(capability).action is not expected
                or (capability is _USE and self._policy.evaluate(_READ).action is not PolicyAction.ALLOW)
                or self._panel is not panel or self._serial != serial):
            raise _ConversationMemoryRefused()

    def _window_ids(self, panel):
        if (not self._root.winfo_viewable() or not panel.pane.winfo_viewable()
                or self._root.grab_current() is not None):
            raise _ConversationMemoryRefused()
        return self._root.winfo_id(), panel.pane.winfo_id()

    def _target(self, panel, serial):
        self._base(panel, serial, _READ)
        app = panel.app()
        if app is None or app.root is not self._root or not app._memory_idle():
            raise _ConversationMemoryRefused()
        snapshot = app._request_review_snapshot(panel.pane, panel.token, panel.generation)
        if snapshot is None or panel.pane._reset_review is not None:
            raise _ConversationMemoryRefused()
        target = _Target(app._conversation, app._conversation_root, app._conversation_view,
                         snapshot, self._window_ids(panel))
        self._base(panel, serial, _READ)
        if not self._same_target(panel, target) or not app._memory_idle():
            raise _ConversationMemoryRefused()
        return target

    def _same_target(self, panel, target):
        app = panel.app()
        return (app is not None and app.root is self._root and not app._closed
                and app._root_alive and not app._reply_closing
                and app._active_view is panel.pane and app._active_token is panel.token
                and app._generation == panel.generation and app._conversation is target.session
                and app._conversation_root is target.root and app._conversation_view is target.authority
                and target.authority is not None and target.session.snapshot is target.snapshot)

    def _time_left(self, started):
        now = self._clock()
        if type(now) is not int or not 0 <= now - started < _REVIEW_NS:
            raise _ConversationMemoryRefused()
        return _REVIEW_NS - (now - started)

    def _require_record_time(self, observed_utc, expires):
        now = self._utc_seconds()
        _time(now)
        if not observed_utc <= now < expires:
            raise _ConversationMemoryRefused()

    def _set_status(self, panel, status):
        if self._panel is panel and panel.status is not None:
            panel.status.configure(text=status)

    def _activate(self, panel, widget, receipt, review):
        self._thread()
        if not self._activation.consume(receipt, widget) or self._panel is not panel:
            return
        if self._busy or self._retiring:
            self.revoke(panel.pane)
            return
        self._busy = True
        try:
            if review is None:
                serial = self._serial + 1
                self.revoke(panel.pane)
                self._begin(panel, serial)
            elif panel.review is review:
                self._base(panel, review.serial, _USE)
                self._submitting = review
                app = panel.app()
                if app is not None:
                    app._conversation_send(panel.pane, panel.token, panel.generation,
                                           memory_review=review)
        except Exception:
            self.revoke(panel.pane)
            try:
                self._set_status(panel, _REFUSED)
            except tk.TclError:
                pass
        finally:
            try:
                if review is not None and self._panel is panel and panel.review is review:
                    self.revoke(panel.pane)
            finally:
                self._busy = False

    def _begin(self, panel, serial):
        target = self._target(panel, serial)
        draft = panel.pane.entry.get()
        digest = _draft_digest(draft)
        started = self._clock()
        if type(started) is not int or started < 0:
            raise _ConversationMemoryRefused()

        def require_current():
            if self._window_ids(panel) != target.window_ids or panel.pane.entry.get() != draft:
                raise _ConversationMemoryRefused()
            self._time_left(started)
            self._base(panel, serial, _READ)
            if not self._same_target(panel, target) or not panel.app()._memory_idle():
                raise _ConversationMemoryRefused()

        require_current()
        with self._custody.open(require_current) as (observed, verify_owner):
            if type(observed) is not _SnapshotRead:
                raise _ConversationMemoryRefused()
            utc = self._utc_seconds()
            proof, context, expires = observed.review(draft, utc)
            review = _Review(target, proof, context, digest, started, utc, serial)

            def verify_display():
                require_current()
                verify_owner()
                self._time_left(started)
                self._require_record_time(utc, expires)
                self._base(panel, serial, _READ)
                if not self._same_target(panel, target):
                    raise _ConversationMemoryRefused()

            verify_display()
            self._present(panel, review, draft, verify_display)
            verify_display()

    def _present(self, panel, review, draft, require_current):
        panel.review = review
        frame = panel.frame = ttk.Frame(panel.pane, name="memory_review")
        controls = ttk.Frame(frame)
        controls.pack(side="top", fill="x")
        use = ttk.Button(controls, name="use_memory", text="Save with this Memory")
        use.pack(side="left", padx=(0, 8))
        ttk.Button(controls, name="cancel_memory", text="Cancel Memory review",
                   command=lambda: self.revoke(panel.pane)).pack(side="left")
        self._activation.bind(use, lambda receipt: self._activate(panel, use, receipt, review))
        text = panel.text = tk.Text(frame, wrap="word", height=7, exportselection=False)
        scrollbar = ttk.Scrollbar(frame, command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        require_current()
        text.insert("1.0", _review_text(draft, review.context))
        text.configure(state="disabled")
        require_current()
        frame.pack(fill="x", before=panel.pane.request_review_button.master)

        serial = review.serial

        def expire():
            self._thread()
            active = self._panel
            if active is not None and self._serial == serial and active.review is not None:
                active.expiry = None
                self.revoke(active.pane)
                self._set_status(active, "Memory review expired.")

        remaining = self._time_left(review.started)
        panel.expiry = self._root.after((remaining + 999_999) // 1_000_000, expire)
        self._set_status(panel, "")

    def claim_confirmation(self, pane, review):
        self._thread()
        if review is not self._submitting or not self._owns_review(pane, review):
            return False
        self._submitting = None
        self._executing = review
        return True

    def _owns_review(self, pane, review):
        panel = self._panel
        return (type(review) is _Review and panel is not None
                and panel.pane is pane and panel.review is review)

    def consume(self, pane, review, session, root, authority, ticket, commit_current):
        self._thread()
        if review is not self._executing or not self._owns_review(pane, review):
            raise _ConversationMemoryRefused()
        panel = self._panel
        self._executing = None  # Spend before the first potentially reentrant seam.
        target = review.target
        draft = ticket.payload
        if (target.session is not session or target.root is not root or target.authority is not authority
                or _draft_digest(draft) != review.draft_digest):
            raise _ConversationMemoryRefused()

        def require_current():
            self._base(panel, review.serial, _USE)
            if (self._window_ids(panel) != target.window_ids or panel.frame is None
                    or not panel.frame.winfo_viewable() or pane.entry.get() != draft
                    or panel.text is None or panel.text.cget("state") != "disabled"
                    or panel.text.get("1.0", "end-1c") != _review_text(draft, review.context)):
                raise _ConversationMemoryRefused()
            self._time_left(review.started)
            self._base(panel, review.serial, _USE)
            if not self._same_target(panel, target) or not commit_current():
                raise _ConversationMemoryRefused()

        result = None
        try:
            require_current()
            with self._custody.open(require_current) as (observed, verify_owner):
                utc = self._utc_seconds()
                _time(utc)
                if type(observed) is not _SnapshotRead or utc < review.observed_utc:
                    raise _ConversationMemoryRefused()
                proof, context, expires = observed.review(draft, utc)
                if proof != review.proof or context != review.context:
                    raise _ConversationMemoryRefused()
                require_current()
                verify_owner()
                self._time_left(review.started)
                self._require_record_time(utc, expires)
                self._base(panel, review.serial, _USE)
                if not self._same_target(panel, target) or not commit_current():
                    raise _ConversationMemoryRefused()
                result = session._commit_with_memory(root, authority, ticket, context)
        except Exception:
            if result is None:
                raise
            # The transcript is already committed. Block future retrieval and
            # report the uncertain cleanup without retrying or undoing the turn.
            self._blocked = True
            return (*result, False)
        return (*result, True)
