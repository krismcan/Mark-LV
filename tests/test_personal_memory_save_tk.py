"""Native Tk acceptance for the isolated synthetic Memory review."""
from __future__ import annotations

import os
import threading
import tkinter as tk
import unittest
from unittest import mock

from nayeon.desktop_alpha import memory_save_window as ui
from nayeon.memory import lifecycle, offline_composition
from nayeon.memory.consent_draft import MemorySaveConsentDraftV1


@unittest.skipUnless(os.name == "nt", "Authoritative native Windows Tk required")
class PersonalMemorySaveTkTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self._close_root)
        self.root.withdraw()
        self.callback_errors = []
        self.root.report_callback_exception = lambda *error: self.callback_errors.append(error)
        self.addCleanup(self.assertEqual, self.callback_errors, [])
        self.wall = 1_800_000_000 * 1_000_000_000
        self.monotonic = 100 * 1_000_000_000
        self.wall_clock = self.enterContext(mock.patch.object(ui, "time_ns", side_effect=lambda: self.wall))
        self.steady_clock = self.enterContext(
            mock.patch.object(ui, "monotonic_ns", side_effect=lambda: self.monotonic))
        for module in (lifecycle, offline_composition):
            add = self.enterContext(mock.patch.object(module, "add_memory_record_v1"))
            self.addCleanup(add.assert_not_called)
        self.window = self._open()

    def _close_root(self):
        if self.root is not None:
            self.root.destroy()
            self.root = None

    def _open(self):
        window = ui.MemorySaveWindow(self.root)
        self.addCleanup(window.close)
        self.root.update()
        return window

    def _review(self, window=None):
        window = self.window if window is None else window
        window._review_button.invoke()
        self.root.update()
        self.assertIsNotNone(window._pending)
        self.assertTrue(window._preview.winfo_viewable())
        self.assertTrue(window._confirm_button.instate(("!disabled",)))
        self.assertTrue(window._cancel_button.instate(("!disabled",)))

    def _assert_finished(self, status):
        self.assertIsNone(self.window._pending)
        self.assertEqual(self.window._preview.cget("text"), "")
        self.assertEqual(self.window._status.cget("text"), status)
        for button in (self.window._review_button, self.window._confirm_button,
                       self.window._cancel_button):
            self.assertTrue(button.instate(("disabled",)))

    def test_explicit_review_and_confirm_consume_exact_inert_preview(self):
        self.assertEqual(self.window._preview.cget("text"), "")
        self.assertIsNone(self.window._pending)
        self.assertTrue(self.window._confirm_button.instate(("disabled",)))
        self.assertTrue(self.window._cancel_button.instate(("disabled",)))
        self.window._confirm_button.invoke()
        self.assertFalse(self.window._confirm())
        self.wall_clock.assert_not_called()
        self.steady_clock.assert_not_called()

        self._review()
        pending = self.window._pending
        self.assertIs(type(pending.draft), MemorySaveConsentDraftV1)
        candidate = pending.draft.candidate
        self.assertEqual(candidate.text, "Synthetic preference: café planetarium exhibits")
        self.assertEqual(candidate.proposed_expires_at_utc, 1_800_086_400)
        self.assertEqual(self.window._preview.cget("text"), (
            "Proposed Memory text\nSynthetic preference: café planetarium exhibits\n\n"
            "Proposed expiration: 2027-01-16 08:00:00 UTC\n"
            "Confirm within 30 seconds of opening the review."
        ))
        self.assertFalse(self.window._begin())
        self.assertIs(self.window._pending, pending)
        self.monotonic += 29_999_999_999
        self.window._confirm_button.invoke()
        self._assert_finished("Review confirmed. No Memory record was saved.")
        self.assertFalse(self.window._confirm())
        self.assertFalse(self.window._cancel())
        self.assertFalse(self.window._begin())
        self._assert_finished("Review confirmed. No Memory record was saved.")

    def test_cancel_revokes_pending_confirmation(self):
        self._review()
        self.window._cancel_button.invoke()
        self._assert_finished("Review cancelled.")
        self.assertFalse(self.window._confirm())
        self._assert_finished("Review cancelled.")

    def test_confirm_at_monotonic_deadline_is_stale(self):
        self._review()
        self.monotonic += 30 * 1_000_000_000
        self.window._confirm_button.invoke()
        self._assert_finished("Review expired or unavailable. Close this window to start over.")
        self.assertFalse(self.window._confirm())

    def test_proposed_expiration_is_also_exclusive(self):
        self._review()
        self.wall += 86_400 * 1_000_000_000
        self.assertFalse(self.window._confirm())
        self._assert_finished("Review expired or unavailable. Close this window to start over.")

    def test_changed_preview_is_refused_and_cleared(self):
        self._review()
        displayed = self.window._preview.cget("text")
        self.window._preview.configure(text=displayed.replace("UTC", "GMT"))
        self.assertFalse(self.window._confirm())
        self._assert_finished("Review expired or unavailable. Close this window to start over.")

    def test_hidden_preview_cannot_be_confirmed(self):
        self._review()
        self.window._preview.pack_forget()
        self.assertFalse(self.window._confirm())
        self._assert_finished("Review expired or unavailable. Close this window to start over.")

    def test_wrong_thread_refused_before_tk_or_review_changes(self):
        self._review()
        pending = self.window._pending
        outcomes = []

        def worker():
            for action in (self.window._begin, self.window._confirm, self.window._cancel,
                           self.window.close, lambda: ui.MemorySaveWindow(self.root)):
                try:
                    outcomes.append(action())
                except Exception as error:
                    outcomes.append(error)

        with mock.patch.object(tk.Toplevel, "__init__", autospec=True) as construct, \
             mock.patch.object(self.window._preview, "winfo_viewable") as viewable:
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            construct.assert_not_called()
            viewable.assert_not_called()
        self.assertEqual([(type(error), str(error)) for error in outcomes],
                         [(RuntimeError, "WRONG_THREAD")] * 5)
        self.assertIs(self.window._pending, pending)
        self.assertTrue(self.window._confirm())

    def test_reentrant_confirm_while_enabling_invalidates_publication(self):
        button = self.window._confirm_button
        original = button.state
        nested = []

        def enable_with_reentry(statespec):
            result = original(statespec)
            if statespec == ("!disabled",):
                nested.append(button.invoke())
            return result

        with mock.patch.object(button, "state", side_effect=enable_with_reentry):
            self.assertFalse(self.window._begin())
        self.assertEqual(len(nested), 1)
        self._assert_finished("Review expired or unavailable. Close this window to start over.")

    def test_reentrant_confirm_at_final_read_invalidates_outer_confirm(self):
        self._review()
        button = self.window._confirm_button
        original = button.instate
        nested = []

        def read_with_reentry(statespec):
            nested.append(self.window._confirm())
            return original(statespec)

        with mock.patch.object(button, "instate", side_effect=read_with_reentry):
            self.assertFalse(self.window._confirm())
        self.assertEqual(nested, [False])
        self._assert_finished("Review expired or unavailable. Close this window to start over.")

    def test_close_cleans_tcl_callbacks_and_stale_callback_cannot_claim_new_window(self):
        self._review()
        child = self.window._window
        old_confirm = self.window._confirm
        command = str(self.window._confirm_button.cget("command"))
        self.assertTrue(self.root.tk.call("info", "commands", command))
        self.root.tk.call(child.protocol("WM_DELETE_WINDOW"))
        self.assertFalse(child.winfo_exists())
        self.assertFalse(self.root.tk.call("info", "commands", command))
        self.assertIsNone(self.window._pending)
        self.window.close()
        successor = self._open()
        self._review(successor)
        self.assertFalse(old_confirm())
        self.assertIsNotNone(successor._pending)
        self.assertTrue(successor._confirm())

    def test_owned_toplevel_destroy_revokes_pending_review(self):
        self._review()
        self.window._window.destroy()
        self.assertIsNone(self.window._pending)
        self.assertFalse(self.window._confirm())
        self.window.close()

    def test_parent_destroy_revokes_pending_review_and_makes_close_idempotent(self):
        self._review()
        self._close_root()
        self.assertIsNone(self.window._pending)
        self.assertFalse(self.window._confirm())
        self.window.close()

    def test_close_during_confirm_disarms_before_tk_returns(self):
        self._review()
        child = self.window._window
        button = self.window._confirm_button
        original = button.instate

        def read_then_close(statespec):
            enabled = original(statespec)
            self.window.close()
            return enabled

        with mock.patch.object(button, "instate", side_effect=read_then_close):
            self.assertFalse(self.window._confirm())
        self.assertFalse(child.winfo_exists())
        self.assertIsNone(self.window._pending)

    def test_cleanup_fault_destroys_dialog_after_revoking_review(self):
        self._review()
        child = self.window._window
        with mock.patch.object(self.window._preview, "configure", side_effect=tk.TclError):
            self.assertFalse(self.window._confirm())
        self.assertFalse(child.winfo_exists())
        self.assertIsNone(self.window._pending)
        self.assertFalse(self.window._confirm())

    def test_constructor_fault_retires_only_its_own_child(self):
        children = self.root.winfo_children()
        with mock.patch.object(tk.Toplevel, "title", side_effect=tk.TclError), \
             self.assertRaises(tk.TclError):
            ui.MemorySaveWindow(self.root)
        self.assertEqual(self.root.winfo_children(), children)
