"""Native Windows Tk tests using synthetic Memory and synthetic UI commands.

Tk Button.invoke exercises the registered command and its binding to the
displayed review. It supplies no evidence of physical input or human consent.
"""
from __future__ import annotations

import gc
import os
from threading import Thread
import tkinter as tk
from tkinter import ttk
import unittest
from unittest import mock
import weakref

from nayeon.desktop_alpha.memory_management_window import MemoryManagementHost
from nayeon.desktop_alpha.memory_local_admission import _LocalMemoryAdmission
from nayeon.memory.management_owner import (
    MemoryManagementOperation as Operation,
    _AdmittedOwner,
    _MemoryManagementOwner,
    _REVIEW_NS,
)
from nayeon.memory.storage_snapshot import MemoryStorageSnapshotV1
from nayeon.memory.windows_snapshot_store import (
    WindowsSnapshotLoadResultV1,
    WindowsSnapshotStoreStatus as StoreStatus,
)
from tests.test_personal_memory_management_owner import _OWNER, _Store


_ORIGINAL = "Synthetic preference: café exhibits"
_REPLACEMENT = "Synthetic preference: observatory exhibits"
_ROOTS = []


def tearDownModule():
    # Retire any Tk cycles on the creator thread, before other modules start
    # unrelated worker threads. See the historical 831-TK-ASYNCDELETE incident.
    gc.collect()
    if any(ref() is not None for ref in _ROOTS):
        raise AssertionError("Memory Tk tests retained an interpreter")
    _ROOTS.clear()


@unittest.skipUnless(os.name == "nt", "Authoritative native Windows Tk required")
class PersonalMemoryManagementTkTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        _ROOTS.append(weakref.ref(self.root))
        self.addCleanup(self._cleanup)
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda kind, error, _trace: self.errors.append(
            (kind.__name__, str(error)))
        self.store = _Store()
        self.ns = 100
        self.utc = 1_800_000_000
        self.identity = _AdmittedOwner(_OWNER, object())
        self.denied = set()
        self.admissions = []
        self.host = MemoryManagementHost(
            self.root, owner_factory=self._owner, admission=self._admission,
            monotonic_clock=lambda: self.ns, utc_seconds=lambda: self.utc,
        )
        self._open()

    def _owner(self, host):
        return _MemoryManagementOwner(host=host, store=self.store,
                                      monotonic_ns=lambda: self.ns,
                                      utc_seconds=lambda: self.utc)

    def _admission(self, operation):
        self.admissions.append(operation)
        return None if operation in self.denied else self.identity

    def _cleanup(self):
        try:
            if getattr(self, "host", None) is not None:
                self.host.close()
            self._close_root()
            self.assertEqual(self.errors, [])
        finally:
            self.host = self.view = self.root = None
            gc.collect()

    def _close_root(self):
        root, self.root = self.root, None
        if root is not None:
            root.destroy()

    def _open(self):
        self.host.open()
        self.root.update()
        self.view = self.host._window
        self.assertTrue(self.view.winfo_viewable())

    def _inspect(self, count):
        self.view.inspect_button.invoke()
        self.assertEqual(self.view.records.size(), count)
        self.assertEqual(self.view.status.cget("text"), f"Read {count} local records.")

    def _entry(self, text):
        self.view.entry.delete(0, "end")
        self.view.entry.insert(0, text)

    def _select_record(self, index):
        self.view.records.selection_set(index)
        self.view.records.event_generate("<<ListboxSelect>>")

    def _inside_review(self, operation, action):
        """Run a synthetic command after Tk maps the real modal and its text."""
        root = self.root
        completed = []
        errors = []
        attempts = 0
        queued = None

        def event():
            nonlocal attempts, queued
            modal = self.host._modal
            attempts += 1
            if (modal is not None and attempts < 50
                    and (not modal.text.winfo_viewable() or modal.text.winfo_width() < 180)):
                queued = root.after(10, event)
                return
            try:
                self.assertIsNotNone(modal)
                self.assertTrue(modal.text.winfo_viewable())
                self.assertIs(modal.view.grab_current(), modal.view)
                action(modal)
                completed.append(True)
            except Exception as error:
                errors.append(error)
            finally:
                if (modal is not None and self.host._modal is modal
                        and modal.choice is None and modal.turn.refusal is None):
                    modal.cancel.invoke()

        queued = root.after(10, event)
        try:
            self.view.review_buttons[operation].invoke()
        finally:
            root.after_cancel(queued)
        if errors:
            raise errors[0]
        self.assertEqual(completed, [True])
        self.assertIsNone(self.host._modal)
        self.assertIsNone(self.host._turn)

    def _assert_display(self, modal, *pieces):
        actual = modal.text.get("1.0", "end-1c")
        self.assertEqual(actual, modal.display)
        self.assertEqual(modal.text.cget("state"), "disabled")
        for piece in pieces:
            self.assertIn(piece, actual)

    def _save(self, text):
        count = len(self.store.snapshot.records) if self.store.snapshot else 0
        self._inspect(count)
        self._entry(text)

        def confirm(modal):
            self._assert_display(modal, f'Proposed text "{text}"', "Affected records (0)",
                                 f"({self.utc + 7 * 86400})")
            self.assertEqual(modal.preview.affected_records, ())
            modal.confirm.invoke()

        self._inside_review(Operation.SAVE, confirm)
        self.assertIsNotNone(self.store.snapshot, self.view.status.cget("text"))
        self.assertEqual(len(self.store.snapshot.records), count + 1)
        self.assertIn("verified by local readback", self.view.status.cget("text"))
        self.assertEqual(self.view.records.size(), 0)
        return next(item for item in self.store.snapshot.records if item.text == text)

    def _ready_save(self):
        self._inspect(0)
        self._entry(_ORIGINAL)

    def _no_write(self):
        self.assertEqual(self.store.writes, [])
        self.assertIsNone(self.store.snapshot)

    def test_local_activation_uses_focused_keyboard_and_rejects_alternate_dispatch(self):
        input_gate = _LocalMemoryAdmission(self.root, clock=lambda: self.ns)
        button = ttk.Button(self.view, text="Synthetic activation")
        button.pack()
        receipts = []

        def receive(receipt):
            self.assertTrue(input_gate.consume(receipt, button))
            receipts.append(receipt)

        input_gate.bind(button, receive)
        self.root.update()
        button.focus_force()
        self.root.update()
        self.assertIs(button.focus_get(), button)
        button.invoke()
        button.event_generate("<<Invoke>>")
        for event in ("<ButtonPress-1>", "<ButtonRelease-1>"):
            button.event_generate(event, x=3, y=3)
            button.event_generate(event, x=3, y=3, time=11, sendevent=True)
        self.assertEqual(receipts, [])
        button.event_generate("<KeyRelease-space>", time=12)
        self.assertEqual(receipts, [])
        button.event_generate("<KeyPress-space>", time=13)
        button.event_generate("<KeyRelease-space>", time=14)
        self.assertEqual(len(receipts), 1)
        self.assertFalse(input_gate.consume(receipts[0], button))
        button.event_generate("<KeyRelease-space>", time=14)
        self.assertEqual(len(receipts), 1)

    def test_live_confirm_binds_tcl_values_during_command_evaluation(self):
        self._ready_save()
        build = self.host._build_modal
        select = self.host._select
        baseline = {}
        diagnostics = {}

        def legacy_values(modal):
            # Compare the values used by the old Tkinter presentation check.
            fields = {"title": modal.view.title(), "children": tuple(modal.view.winfo_children()),
                      "tags": modal.text.tag_names(), "selection": modal.text.tag_configure("sel"),
                      "font": modal.text.tk.call("font", "actual", modal.text.cget("font"))}
            for name, widget in zip(("text", "scrollbar", "confirm", "cancel"), modal.widgets):
                fields[f"{name}.grid"] = widget.grid_info()
                for option, description in widget.configure().items():
                    fields[f"{name}.{option}"] = description[-1]
            return fields

        def capture(*args):
            modal = build(*args)
            baseline.update(legacy_values(modal))
            return modal

        def diagnose(stage, modal):
            changes = []
            for field, value in legacy_values(modal).items():
                prior = baseline[field]
                if prior != value:
                    changes.append((field, getattr(prior, "typename", type(prior).__name__),
                                    getattr(value, "typename", type(value).__name__),
                                    str(prior) == str(value)))
            diagnostics[stage] = changes

        def observe(active, confirm):
            if confirm:
                diagnose("inside confirm", active)
            select(active, confirm)

        def invoke(modal):
            diagnose("mapped", modal)
            with mock.patch.object(self.host, "_select", new=observe):
                modal.confirm.invoke()
            if os.environ.get("NAYEON_MEMORY_TK_DIAGNOSTICS") == "1":
                print(f"Tk legacy differences (field, before type, after type, text equal) {diagnostics}")
            self.assertIn("inside confirm", diagnostics)
            self.assertIs(modal.choice, True, f"Legacy presentation differences {diagnostics}")

        with mock.patch.object(self.host, "_build_modal", new=capture):
            self._inside_review(Operation.SAVE, invoke)
        self.assertIn("verified by local readback", self.view.status.cget("text"))
        self.assertEqual(len(self.store.writes), 1)

    def test_explicit_inspect_save_and_correct_keep_bound_expiry(self):
        self.assertEqual(self.store.loads, 0)
        self.assertEqual(self.admissions, [])
        self.assertTrue(self.view.review_buttons[Operation.SAVE].instate(("disabled",)))
        saved = self._save(_ORIGINAL)
        self._inspect(1)
        self._select_record(0)
        self.assertIn(saved.record_id, self.view.detail.get("1.0", "end-1c"))
        self.assertIn(_ORIGINAL, self.view.detail.get("1.0", "end-1c"))
        self._entry(_REPLACEMENT)
        self.utc += 1

        def confirm(modal):
            self._assert_display(modal, saved.record_id, "Revision 1", _ORIGINAL, _REPLACEMENT,
                                 f"({saved.expires_at_utc})", "Affected records (1)")
            self.assertEqual(modal.preview.affected_records[0].text, saved.text)
            self.assertEqual(len(self.store.writes), 1)
            modal.confirm.invoke()

        self._inside_review(Operation.CORRECT, confirm)
        self._inspect(1)
        corrected, = self.store.snapshot.records
        self.assertEqual((corrected.record_id, corrected.revision, corrected.text,
                          corrected.expires_at_utc),
                         (saved.record_id, 2, _REPLACEMENT, saved.expires_at_utc))
        self.assertEqual(len(self.store.writes), 2)

    def test_remove_exact_selection_and_clear_full_scrollable_snapshot(self):
        removed = self._save("Synthetic record to remove")
        self._save("Synthetic remaining record " + "x" * 970 + " END ONE")
        self._save("Synthetic remaining record " + "y" * 970 + " END TWO")
        self._save("Synthetic remaining record " + "z" * 970 + " END THREE")
        self._inspect(4)
        index = self.store.snapshot.records.index(removed)
        self._select_record(index)

        def remove(modal):
            self._assert_display(modal, removed.record_id, removed.text,
                                 "Affected records (1)", "Copies may remain.")
            modal.confirm.invoke()

        self._inside_review(Operation.REMOVE, remove)
        self._inspect(3)
        remaining = self.store.snapshot.records

        def clear(modal):
            self._assert_display(modal, "Affected records (3)", "END ONE", "END TWO", "END THREE",
                                 "Logical deletion", *(item.record_id for item in remaining))
            self.assertLess(modal.text.yview()[1], 1)
            modal.text.yview_moveto(1.0)
            self.assertEqual(modal.text.yview()[1], 1)
            modal.confirm.invoke()

        self._inside_review(Operation.CLEAR, clear)
        self._inspect(0)
        self.assertEqual(self.store.snapshot.records, ())

    def test_cancel_and_stale_callback_do_not_supply_successor_decision(self):
        self._ready_save()
        stale = []
        commands = []

        def cancel(modal):
            stale.append(lambda: self.host._select(modal, True))
            commands.append(str(modal.confirm.cget("command")))
            modal.cancel.invoke()

        self._inside_review(Operation.SAVE, cancel)
        self.assertIn("cancelled", self.view.status.cget("text"))
        self.assertFalse(self.root.tk.call("info", "commands", commands[0]))
        self._no_write()
        self._ready_save()

        def successor(modal):
            stale[0]()
            self.assertIsNone(modal.choice)
            self._no_write()
            modal.confirm.invoke()

        self._inside_review(Operation.SAVE, successor)
        self.assertEqual(len(self.store.writes), 1)

    def test_busy_and_stale_snapshots_require_explicit_inspect(self):
        self.store.load_hook = lambda: WindowsSnapshotLoadResultV1(StoreStatus.BUSY)
        self.view.inspect_button.invoke()
        self.assertIn("busy", self.view.status.cget("text"))
        self.assertEqual(self.store.loads, 1)
        self.store.load_hook = None
        self._ready_save()

        def changed(modal):
            self.store.publish(MemoryStorageSnapshotV1(_OWNER))
            modal.confirm.invoke()

        self._inside_review(Operation.SAVE, changed)
        self.assertIn("Memory changed", self.view.status.cget("text"))
        self.assertEqual(self.store.writes, [])
        self.assertTrue(self.view.review_buttons[Operation.SAVE].instate(("disabled",)))

    def test_policy_denial_and_same_namespace_new_tenure_revoke_review(self):
        for replace_tenure in (False, True):
            with self.subTest(replace_tenure=replace_tenure):
                self.denied.clear()
                self._ready_save()

                def lost(modal):
                    if replace_tenure:
                        self.identity = _AdmittedOwner(_OWNER, object())
                    else:
                        self.denied.add(Operation.SAVE)
                    modal.confirm.invoke()

                self._inside_review(Operation.SAVE, lost)
                self._no_write()

    def test_altered_preview_layout_and_form_refuse_even_with_live_confirm(self):
        def replace_text(modal):
            modal.text.configure(state="normal")
            modal.text.insert("1.0", "Different text\n")
            modal.text.configure(state="disabled")

        def hide_with_tag(modal):
            modal.text.tag_add("concealed", "1.0", "end")
            modal.text.tag_configure("concealed", elide=True)

        def forward_confirm(modal):
            command = str(modal.confirm.cget("command"))
            modal.confirm.configure(command=lambda: modal.confirm.tk.call(command))

        for alter in (replace_text, hide_with_tag, lambda modal: modal.text.grid_remove(),
                      lambda modal: modal.confirm.configure(text="Dismiss"), forward_confirm,
                      lambda _modal: self._entry("Other synthetic text")):
            with self.subTest(alter=alter):
                self._ready_save()

                def altered(modal):
                    alter(modal)
                    modal.confirm.invoke()

                self._inside_review(Operation.SAVE, altered)
                self._no_write()
                self.assertIn("unavailable", self.view.status.cget("text"))

    def test_failed_tk_round_trip_refuses_before_confirm(self):
        self._ready_save()
        get = tk.Text.get

        def wrong_readback(widget, *indices):
            result = get(widget, *indices)
            return result + " altered" if "Proposed text" in result else result

        with mock.patch.object(tk.Text, "get", wrong_readback):
            self.view.review_buttons[Operation.SAVE].invoke()
        self._no_write()
        self.assertFalse(any(isinstance(child, tk.Toplevel) for child in self.view.winfo_children()))
        self.assertIsNone(self.host._modal)

    def test_form_change_during_owner_post_review_check_refuses_before_write(self):
        self._ready_save()
        checks = []

        def change_form():
            checks.append(True)
            self._entry("Changed after review")

        def confirm(modal):
            modal.confirm.invoke()
            self.assertIs(modal.choice, True)
            self.store.load_hook = change_form

        self._inside_review(Operation.SAVE, confirm)
        self.assertEqual(checks, [True])
        self._no_write()

    def test_deadline_and_monotonic_reversal_refuse_confirm(self):
        for elapsed in (_REVIEW_NS, -1):
            with self.subTest(elapsed=elapsed):
                self._ready_save()

                def expired(modal):
                    self.ns += elapsed
                    modal.confirm.invoke()

                self._inside_review(Operation.SAVE, expired)
                self.assertIn("expired", self.view.status.cget("text"))
                self._no_write()

    def test_timer_ends_modal_without_input_and_retires_tcl_callback(self):
        self._ready_save()
        after = self.root.after
        timers = {}

        def accelerate(milliseconds, callback, *args):
            self.assertGreater(milliseconds, 0)

            def timeout():
                self.ns += _REVIEW_NS
                callback(*args)

            timer = after(1, timeout)
            command, _kind = self.root.tk.splitlist(self.root.tk.call("after", "info", timer))
            timers[timer] = command
            return timer

        with mock.patch.object(self.root, "after", side_effect=accelerate):
            self.view.review_buttons[Operation.SAVE].invoke()
        self.assertIn("expired", self.view.status.cget("text"))
        self.assertIsNone(self.host._modal)
        timer, = timers
        self.assertNotIn(timer, self.root.tk.splitlist(self.root.tk.call("after", "info")))
        self.assertFalse(self.root.tk.call("info", "commands", timers[timer]))
        self._no_write()

    def test_duplicate_and_reentrant_commands_revoke_before_effect(self):
        def duplicate(modal):
            modal.confirm.invoke()
            self.assertIs(modal.choice, True)
            modal.confirm.invoke()

        def reenter(modal):
            self.view.inspect_button.invoke()
            modal.confirm.invoke()

        def reenter_on_read(modal):
            read = modal.text.get

            def nested(*indices):
                modal.confirm.invoke()
                return read(*indices)

            with mock.patch.object(modal.text, "get", side_effect=nested):
                modal.confirm.invoke()

        for action in (duplicate, reenter, reenter_on_read):
            with self.subTest(action=action):
                self._ready_save()
                self._inside_review(Operation.SAVE, action)
                self._no_write()

    def test_wrong_thread_refused_before_tk_admission_or_decision(self):
        self._ready_save()
        outcomes = []

        def adversary(modal):
            before = list(self.admissions)

            def worker():
                for command in (self.host.open, self.host.close,
                                lambda: self.host.admitted_owner(Operation.SAVE),
                                lambda: self.host._select(modal, True),
                                lambda: self.host._run(self.view, Operation.INSPECT)):
                    try:
                        command()
                    except RuntimeError as error:
                        outcomes.append(str(error))

            thread = Thread(target=worker, daemon=True)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(self.admissions, before)
            self.assertIsNone(modal.choice)
            modal.cancel.invoke()

        self._inside_review(Operation.SAVE, adversary)
        self.assertEqual(outcomes, ["WRONG_THREAD"] * 5)
        self._no_write()

    def test_modal_close_unmap_navigation_and_reopen_revoke(self):
        def confirm_then_close(modal):
            modal.confirm.invoke()
            self.assertIs(modal.choice, True)
            self.host.close()

        for action in (lambda modal: modal.view.destroy(), lambda modal: modal.view.withdraw(),
                       lambda _modal: self.host.open(), confirm_then_close):
            with self.subTest(action=action):
                self._ready_save()
                self._inside_review(Operation.SAVE, action)
                self._no_write()
                self.host.close()
                self._open()
                self.assertTrue(self.view.review_buttons[Operation.SAVE].instate(("disabled",)))
                self.assertIsNone(self.root.grab_current())

    def test_management_unmap_revokes_and_clears_cached_readback_on_map(self):
        self._save(_ORIGINAL)
        self._inspect(1)
        self._select_record(0)
        self._entry(_REPLACEMENT)
        self.view.withdraw()
        self.root.update()
        self.view.deiconify()
        self.root.update()
        self.assertEqual(self.view.records.size(), 0)
        self.assertEqual(self.view.detail.get("1.0", "end-1c"), "")
        self.assertEqual(self.view.entry.get(), "")
        self.assertTrue(self.view.review_buttons[Operation.REMOVE].instate(("disabled",)))

    def test_parent_destroy_unwinds_review_without_write_or_stale_tcl_work(self):
        self._ready_save()
        root = self.root
        commands = []

        def close_root(modal):
            commands.append(str(modal.confirm.cget("command")))
            self._close_root()

        self._inside_review(Operation.SAVE, close_root)
        self.assertIsNone(self.host._window)
        self.assertFalse(root.tk.call("info", "commands", commands[0]))
        self.host.close()
        self._no_write()

    def test_uncertain_write_reopens_latched_and_reconciles_only_on_request(self):
        self._ready_save()

        def uncertain(snapshot):
            self.store.publish(snapshot)
            raise OSError("synthetic interruption after publication")

        self.store.write_hook = uncertain
        self._inside_review(Operation.SAVE, lambda modal: modal.confirm.invoke())
        self.assertIn("outcome uncertain", self.view.status.cget("text"))
        self.assertEqual(len(self.store.writes), 1)
        self.host.close()
        loads = self.store.loads
        self._open()
        self.assertEqual(self.store.loads, loads)
        self.assertTrue(self.view.review_buttons[Operation.SAVE].instate(("disabled",)))
        self.store.load_hook = lambda: WindowsSnapshotLoadResultV1(StoreStatus.BUSY)
        self.view.reconcile_button.invoke()
        self.assertIn("Select Reconcile readback when ready", self.view.status.cget("text"))
        self.assertEqual(len(self.store.writes), 1)
        self.store.load_hook = None
        self.view.reconcile_button.invoke()
        self.assertIn("intended snapshot", self.view.status.cget("text"))
        self.assertEqual(len(self.store.writes), 1)
        self._inspect(1)
