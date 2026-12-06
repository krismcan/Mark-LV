"""Standalone Tk review of one built-in synthetic Memory save draft.

Confirmation ends the local review and updates the dialog. There is no
consent output, lifecycle mutation, or save callback for a host to consume.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import threading
from time import monotonic_ns, time_ns
import tkinter as tk
from tkinter import ttk

from nayeon.memory.consent_draft import MemorySaveConsentDraftV1
from nayeon.memory.contracts import MemoryContractError, MemoryDraftV1, SourceKind


_NANOSECONDS = 1_000_000_000
_REVIEW_SECONDS = 30
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UNAVAILABLE = "Review expired or unavailable. Close this window to start over."
_CONFIRMED = "Review confirmed. No Memory record was saved."


@dataclass(frozen=True, slots=True, repr=False)
class _Review:
    draft: MemorySaveConsentDraftV1
    started_ns: int

    @property
    def display(self) -> str:
        candidate = self.draft.candidate
        expiry = _UTC_EPOCH + timedelta(seconds=candidate.proposed_expires_at_utc)
        return (f"Proposed Memory text\n{candidate.text}\n\n"
                f"Proposed expiration: {expiry:%Y-%m-%d %H:%M:%S} UTC\n"
                f"Confirm within {_REVIEW_SECONDS} seconds of opening the review.")

    def is_fresh(self) -> bool:
        candidate = self.draft.candidate
        elapsed_ns = monotonic_ns() - self.started_ns
        now_utc = time_ns() // _NANOSECONDS
        return (0 <= elapsed_ns < _REVIEW_SECONDS * _NANOSECONDS
                and candidate.captured_at_utc <= now_utc < candidate.proposed_expires_at_utc)


class MemorySaveWindow:
    """One review per dialog on a caller-owned, same-thread Tk root."""

    def __init__(self, parent: tk.Tk) -> None:
        if type(parent) is not tk.Tk:
            raise TypeError("A Tk root is required")
        # An empty eval checks the Tcl apartment without queuing work or
        # changing widgets.
        try:
            parent.tk.eval("")
        except RuntimeError:
            raise RuntimeError("WRONG_THREAD") from None

        self._creator = threading.current_thread()
        self._pending: _Review | None = None
        self._started = self._busy = self._closed = self._destroying = False
        # Keep the exact child available for cleanup if construction fails.
        self._window = window = tk.Toplevel.__new__(tk.Toplevel)
        try:
            tk.Toplevel.__init__(window, parent)
            window.bind("<Destroy>", self._destroyed, add="+")
            window.protocol("WM_DELETE_WINDOW", self.close)
            window.title("Nayeon | Offline Memory review")

            body = ttk.Frame(window, padding=16)
            body.pack(fill="both", expand=True)
            ttk.Label(body, text="Synthetic Memory preview. Confirm only ends this review.",
                      wraplength=430).pack(anchor="w")
            self._preview = ttk.Label(body, wraplength=430, justify="left")
            self._preview.pack(anchor="w", fill="x", pady=12)
            self._status = ttk.Label(body, text="Select Review Memory save to begin.",
                                     wraplength=430)
            self._status.pack(anchor="w")

            buttons = ttk.Frame(body)
            buttons.pack(anchor="w", pady=(12, 0))
            self._review_button = ttk.Button(buttons, text="Review Memory save", command=self._begin)
            self._confirm_button = ttk.Button(buttons, text="Confirm", state="disabled",
                                              command=self._confirm)
            self._cancel_button = ttk.Button(buttons, text="Cancel", state="disabled",
                                             command=self._cancel)
            for button in (self._review_button, self._confirm_button, self._cancel_button,
                           ttk.Button(buttons, text="Close", command=self.close)):
                button.pack(side="left", padx=(0, 8))
        except Exception:
            if "_w" in vars(window):
                self.close()
            raise

    def _thread(self) -> None:
        if threading.current_thread() is not self._creator:
            raise RuntimeError("WRONG_THREAD")

    def _begin(self) -> bool:
        self._thread()
        if self._closed or self._started:
            return False
        self._started = self._busy = True
        published = False
        try:
            started_ns = monotonic_ns()
            captured = time_ns() // _NANOSECONDS
            candidate = MemoryDraftV1(
                owner_namespace="a" * 32,
                text="Synthetic preference: café planetarium exhibits",
                source=SourceKind.EXPLICIT_USER,
                source_reference="human-save",
                captured_at_utc=captured,
                proposed_expires_at_utc=captured + 86400,
            )
            review = _Review(MemorySaveConsentDraftV1(
                owner_namespace=candidate.owner_namespace,
                candidate_id="b" * 32,
                candidate=candidate,
            ), started_ns)
            self._pending = review
            self._review_button.state(("disabled",))
            self._preview.configure(text=review.display)
            self._status.configure(text="Review the text and expiration, then Confirm or Cancel.")
            self._cancel_button.state(("!disabled",))
            self._confirm_button.state(("!disabled",))
            published = self._matches(review)
            return published
        except (MemoryContractError, tk.TclError):
            return False
        finally:
            try:
                if not published:
                    self._finish(_UNAVAILABLE)
            finally:
                self._busy = False

    def _matches(self, review: _Review) -> bool:
        return (self._pending is review
                and self._preview.cget("text") == review.display
                and self._confirm_button.instate(("!disabled",))
                and review.is_fresh()
                and self._pending is review)

    def _claimable(self) -> _Review | None:
        if self._busy:
            # Reentry before the decision invalidates the outer operation.
            self._pending = None
        return self._pending

    def _confirm(self) -> bool:
        self._thread()
        review = self._claimable()
        if review is None:
            return False
        self._busy = True
        matched = False
        try:
            matched = bool(self._preview.winfo_viewable()) and self._matches(review)
        except tk.TclError:
            pass
        finally:
            try:
                finished = self._finish(_CONFIRMED if matched else _UNAVAILABLE)
            finally:
                self._busy = False
        return matched and finished

    def _cancel(self) -> bool:
        self._thread()
        if self._claimable() is None:
            return False
        self._busy = True
        try:
            return self._finish("Review cancelled.")
        finally:
            self._busy = False

    def _finish(self, message: str) -> bool:
        self._pending = None  # Consume before touching Tk.
        if self._closed:
            return False
        try:
            for button in (self._review_button, self._confirm_button, self._cancel_button):
                button.state(("disabled",))
            self._preview.configure(text="")
            self._status.configure(text=message)
        except tk.TclError:
            # Faulted controls cannot be left displaying the old review.
            self.close()
        return not self._closed

    def _destroyed(self, event: tk.Event) -> None:
        self._thread()
        if event.widget is self._window:
            self._closed = True
            self._pending = None
            self._window = None

    def close(self) -> None:
        self._thread()
        self._closed = True
        self._pending = None
        if self._window is None or self._destroying:
            return
        self._destroying = True
        try:
            self._window.destroy()
            self._window = None
        finally:
            self._destroying = False
