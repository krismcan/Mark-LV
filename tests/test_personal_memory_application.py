"""Native Tk root integration with synthetic storage and local input."""

from __future__ import annotations

from contextlib import ExitStack
import gc
import os
from threading import Thread
import tkinter as tk
import unittest
from unittest import mock
import weakref

from nayeon.config.document import PresentationConfigurationDocumentV1
from nayeon.desktop_alpha import application, presentation_profile_owner
from nayeon.desktop_alpha.memory_application_composition import (
    _IsolatedJournaledMemoryApplication,
    _MemoryApplication,
    _ReleaseCandidateMemoryApplication,
)
from nayeon.desktop_alpha.offline_completion_admission import CompletionState
from nayeon.memory.management_owner import (
    MemoryManagementOperation as Operation,
    MemoryManagementStatus as Status,
    _REVIEW_NS,
)
from nayeon.memory import windows_owner_identity, windows_snapshot_store
from nayeon.memory import windows_mutation_journal as native_journal
from nayeon.memory.mutation_journal import MutationStage as Stage, decode_mutation_journal_v1
from tests.test_personal_memory_management_owner import _OTHER, _OWNER, _Store
from tests.test_personal_memory_windows_snapshot_protection import _FakeDpapi, _resolved
from tests.test_personal_memory_windows_transaction import (
    _DualFilesystem,
    _NATIVE,
    _NativeTransactionFixture,
    _Port,
    _fixture_ack,
    _fs,
    _journal,
    _owner,
    _state,
)


_TEXT = "Synthetic preference for planetarium exhibits"
_ROOTS = []


def tearDownModule():
    # Retire test-owned Tcl cycles on their creator before later worker tests.
    gc.collect()
    if any(ref() is not None for ref in _ROOTS):
        raise AssertionError("Memory application tests retained a Tk root")
    _ROOTS.clear()


class _SyntheticPorts(_Store):
    entry_available = True

    def __init__(self):
        super().__init__()
        self.namespace = _OWNER
        self.denied = set()
        self.admissions = []
        self.admission_hook = None

    def admit(self, operation):
        self.admissions.append(operation)
        if self.admission_hook is not None:
            self.admission_hook()
        if operation in self.denied:
            return None
        return windows_owner_identity.WindowsMemoryOwnerResultV1(
            windows_owner_identity.WindowsMemoryOwnerStatus.RESOLVED, self.namespace)


@unittest.skipUnless(os.name == "nt", "Authoritative native Windows Tk required")
class PersonalMemoryApplicationTests(unittest.TestCase):
    def setUp(self):
        self.errors = []
        self.app = None
        profile = mock.Mock()
        profile.load_for_edit.return_value = mock.Mock(
            document=PresentationConfigurationDocumentV1(), snapshot=mock.Mock(present=False))
        self.enterContext(mock.patch.object(presentation_profile_owner,
                                          "create_production_presentation_profile_owner",
                                          return_value=profile))
        self.native = []
        for module, name in (
            (windows_owner_identity, "resolve_current_windows_memory_owner_v1"),
            (windows_snapshot_store, "load_windows_memory_snapshot_v1"),
            (windows_snapshot_store, "create_windows_memory_snapshot_v1"),
            (windows_snapshot_store, "update_windows_memory_snapshot_v1"),
        ):
            self.native.append(self.enterContext(mock.patch.object(
                module, name, side_effect=AssertionError("Native Memory access in synthetic test"))))
        self.store = _SyntheticPorts()
        self._new_root()
        self.addCleanup(self._cleanup)

    def _new_root(self):
        self.root = tk.Tk()
        _ROOTS.append(weakref.ref(self.root))
        self.root.report_callback_exception = lambda kind, error, _trace: self.errors.append(
            (kind.__name__, str(error)))

    def _cleanup(self):
        try:
            if self.app is not None:
                self.app.close()
            try:
                if self.root.winfo_exists():
                    self.root.destroy()
            except tk.TclError:
                pass
            self.assertEqual(self.errors, [])
            for native in self.native:
                native.assert_not_called()
        finally:
            self.app = self.root = None
            gc.collect()

    def _launch(self, *, synthetic=True):
        if synthetic:
            # Replace only the root's private composition seam. Real navigation,
            # management, review, owner, and verification all remain in the path.
            with mock.patch.object(application, "_create_memory_application",
                                   side_effect=self._compose):
                self.app = application.OfflineWorkspaceApplication(self.root)
        else:
            self.app = application.OfflineWorkspaceApplication(self.root)
        self.root.update()

    def _compose(self, root, *, is_idle):
        return _MemoryApplication(root, is_idle=is_idle, ports=self.store)

    @property
    def memory(self):
        return self.app._memory

    @property
    def host(self):
        return self.memory._host

    def _navigate(self, name):
        button, = (button for button in self.app.workspace.navigation_buttons
                   if button.winfo_name() == name)
        button.invoke()

    def _open(self):
        self._navigate("memory")
        self.root.update()
        view = self.host._window
        self.assertTrue(view.winfo_viewable())
        return view

    def _ready_save(self):
        view = self._open()
        view.inspect_button.invoke()
        self.assertIsNotNone(view.inspection)
        view.entry.insert(0, _TEXT)
        return view

    def _review(self, view, action, *, trigger=None):
        completed = []
        failures = []
        attempts = 0
        timer = None

        def on_review():
            nonlocal attempts, timer
            modal = self.host._modal
            attempts += 1
            if (modal is not None and attempts < 50
                    and (not modal.text.winfo_viewable() or modal.text.winfo_width() < 180)):
                timer = self.root.after(10, on_review)
                return
            try:
                self.assertIsNotNone(modal)
                self.assertTrue(modal.text.winfo_viewable())
                self.assertIs(modal.view.grab_current(), modal.view)
                action(modal)
                completed.append(True)
            except Exception as error:
                failures.append(error)
            finally:
                if (modal is not None and self.host._modal is modal
                        and modal.choice is None and modal.turn.refusal is None):
                    modal.cancel.invoke()

        timer = self.root.after(10, on_review)
        try:
            if trigger is None:
                view.review_buttons[Operation.SAVE].invoke()
            else:
                trigger()
        finally:
            self.root.after_cancel(timer)
        if failures:
            raise failures[0]
        self.assertEqual(completed, [True])
        self.assertIsNone(self.host._turn)
        self.assertIsNone(self.host._modal)

    def test_default_has_no_memory_navigation_or_native_access(self):
        self._launch(synthetic=False)
        view = self.app._active_view
        self.assertEqual([button.winfo_name() for button in self.app.workspace.navigation_buttons],
                         ["conversation", "settings", "connection"])
        self.app.show_memory()
        self.assertIs(self.app._active_view, view)
        self.assertIsNone(self.host)
        # Even a direct use of the dormant native ports fails before resolution or storage.
        ports = self.memory._ports
        for action in (lambda: ports.admit(Operation.INSPECT), ports.load,
                       lambda: ports.create(None),
                       lambda: ports.update(None, expected_revision="1" * 64)):
            with self.assertRaises(PermissionError):
                action()

    def test_lazy_single_window_inspection_and_reviewed_synthetic_save(self):
        self._launch()
        self.assertIsNone(self.host)
        self.assertEqual((self.store.admissions, self.store.loads, self.store.writes), ([], 0, []))
        view = self._open()
        tenure = self.memory._tenure
        self.assertIs(view, self._open())
        self.assertIs(self.memory._tenure, tenure)
        self.assertEqual([child for child in self.root.winfo_children()
                          if isinstance(child, tk.Toplevel)], [view])
        self.assertEqual((self.store.admissions, self.store.loads, self.store.writes), ([], 0, []))
        self.assertTrue(view.review_buttons[Operation.SAVE].instate(("disabled",)))
        view.inspect_button.invoke()
        self.assertEqual(self.store.loads, 1)
        self.assertEqual(set(self.store.admissions), {Operation.INSPECT})
        self.assertEqual(view.status.cget("text"), "Read 0 local records.")
        self.assertEqual(self.store.writes, [])
        view.entry.insert(0, _TEXT)

        def confirm(modal):
            self.assertIn(f'Proposed text "{_TEXT}"', modal.text.get("1.0", "end-1c"))
            self.assertEqual(self.store.writes, [])
            modal.confirm.invoke()

        self._review(view, confirm)
        self.assertEqual(len(self.store.writes), 1)
        self.assertEqual(self.store.snapshot.records[0].text, _TEXT)
        self.assertIn("verified by local readback", view.status.cget("text"))
        view.inspect_button.invoke()
        self.assertEqual(view.records.size(), 1)

    def test_navigation_after_confirm_retires_tenure_and_preserves_conversation(self):
        self._launch()
        original = self.app._conversation.snapshot
        view = self._ready_save()
        tenure, host = self.memory._tenure, self.host

        def navigate(modal):
            modal.confirm.invoke()
            self.assertIs(modal.choice, True)
            self._navigate("connection")
            self.assertIsNone(self.memory._tenure)

        self._review(view, navigate)
        self.assertFalse(view.winfo_exists())
        self.assertEqual(self.app._active_view.winfo_name(), "connection_view")
        self._navigate("conversation")
        self.assertIs(self.app._conversation.snapshot, original)
        reopened = self._open()
        self.assertIs(self.host, host)
        self.assertIsNot(self.memory._tenure, tenure)
        self.assertTrue(reopened.review_buttons[Operation.SAVE].instate(("disabled",)))
        self.assertEqual(self.store.writes, [])

    def test_window_close_and_unmap_retire_the_opening(self):
        self._launch()
        view = self._ready_save()
        tenure = self.memory._tenure
        view.tk.call(view.protocol("WM_DELETE_WINDOW"))
        self.assertIsNone(self.memory._tenure)
        self.assertFalse(view.winfo_exists())
        reopened = self._open()
        self.assertIsNot(self.memory._tenure, tenure)
        reopened.withdraw()
        self.root.update()
        self.assertIsNone(self.memory._tenure)
        again = self._open()
        self.assertIsNot(again, reopened)
        self.assertFalse(reopened.winfo_exists())
        self.assertEqual(self.store.loads, 1)
        self.assertEqual(self.store.writes, [])

    def _shutdown_during_review(self, close):
        view = self._ready_save()
        commands = []

        def shutdown(modal):
            commands.append(str(modal.confirm.cget("command")))
            modal.confirm.invoke()
            self.assertIs(modal.choice, True)
            close()

        self._review(view, shutdown)
        self.assertTrue(self.app._closed)
        self.assertIsNone(self.memory._tenure)
        self.assertIsNone(self.host._window)
        self.assertFalse(self.root.tk.call("info", "commands", commands[0]))
        self.app.show_memory()
        self.assertEqual(self.store.writes, [])

    def test_application_shutdown_revokes_a_chosen_review(self):
        self._launch()
        self._shutdown_during_review(self.app.close)

    def test_external_root_destroy_revokes_a_chosen_review(self):
        self._launch()
        self._shutdown_during_review(self.root.destroy)

    def test_incompatible_turns_refuse_memory_without_deferring_or_leaving_pane(self):
        self._launch()
        view = self.app._active_view
        for owner, field, value in (
            (self.app, "_busy", True),
            (self.app, "_reply_busy", True),
            (self.app, "_reply_ticket", object()),
            (self.app._reply_owner, "_thread", object()),
            (self.app, "_connection_opening", True),
            (self.app, "_connection", object()),
            (self.app._completion, "_state", CompletionState.PENDING),
        ):
            with self.subTest(field=field), mock.patch.object(owner, field, value):
                self._navigate("memory")
                self.assertIs(self.app._active_view, view)
                self.assertIsNone(self.host)
                self.assertIsNone(self.app._reply_navigation)
        dialog = tk.Toplevel(self.root)
        self.root.update()
        try:
            dialog.grab_set()
            self._navigate("memory")
            self.assertIs(self.app._active_view, view)
            self.assertIsNone(self.host)
        finally:
            dialog.destroy()
        self.assertEqual(self.store.admissions, [])

    def test_reentrant_open_and_admission_revoke_the_outer_dispatch(self):
        self._launch()
        construct = tk.Toplevel.__init__

        def reenter_open(view, *args, **kwargs):
            self._navigate("memory")
            construct(view, *args, **kwargs)

        with mock.patch.object(tk.Toplevel, "__init__", new=reenter_open):
            self._navigate("memory")
        self.assertIsNone(self.memory._tenure)
        self.assertIsNone(self.host._window)
        self.assertFalse(any(isinstance(child, tk.Toplevel) for child in self.root.winfo_children()))
        view = self._open()
        self.store.admission_hook = lambda: self._navigate("memory")
        view.inspect_button.invoke()
        self.assertIsNone(self.memory._tenure)
        self.assertIsNone(self.host._window)
        self.assertEqual(self.store.loads, 0)
        self.assertEqual(self.store.writes, [])

    def test_wrong_thread_refuses_before_memory_composition(self):
        self._launch()
        errors = []

        def open_memory():
            try:
                self.app.show_memory()
            except RuntimeError as error:
                errors.append(str(error))

        worker = Thread(target=open_memory)
        worker.start()
        worker.join()
        del worker
        self.assertEqual(errors, ["WRONG_THREAD"])
        self.assertIsNone(self.host)
        self.assertEqual(self.store.admissions, [])

    def test_operation_denial_and_owner_change_require_new_entry_and_inspection(self):
        self._launch()
        view = self._ready_save()
        loads, tenure = self.store.loads, self.memory._tenure
        self.store.denied.add(Operation.SAVE)
        view.review_buttons[Operation.SAVE].invoke()
        self.assertFalse(view.winfo_exists())
        self.assertEqual(self.store.loads, loads)
        self.assertEqual(self.store.writes, [])
        self.store.denied.clear()
        view = self._ready_save()
        self.assertIsNot(self.memory._tenure, tenure)

        def change_owner(modal):
            self.store.namespace = _OTHER
            modal.confirm.invoke()

        self._review(view, change_owner)
        self.assertIsNone(self.memory._tenure)
        self.assertFalse(view.winfo_exists())
        self.assertEqual(self.store.writes, [])
        reopened = self._open()
        reopened.inspect_button.invoke()
        self.assertEqual(reopened.inspection.snapshot.owner_namespace, _OTHER)

    def test_uncertain_write_survives_navigation_and_cannot_claim_old_tenure(self):
        self._launch()
        view = self._ready_save()
        tenure, host = self.memory._tenure, self.host

        def uncertain(snapshot):
            self.store.publish(snapshot)
            raise OSError("Synthetic interrupted publication")

        self.store.write_hook = uncertain
        self._review(view, lambda modal: modal.confirm.invoke())
        self.assertIn("outcome uncertain", view.status.cget("text"))
        self._navigate("conversation")
        loads = self.store.loads
        reopened = self._open()
        self.assertIs(self.host, host)
        self.assertIsNot(self.memory._tenure, tenure)
        self.assertEqual(self.store.loads, loads)
        self.assertIn("outcome uncertain", reopened.status.cget("text"))
        reopened.reconcile_button.invoke()
        self.assertEqual(self.store.loads, loads)
        self.assertTrue(host._uncertain)
        reopened.inspect_button.invoke()
        self.assertTrue(reopened.review_buttons[Operation.SAVE].instate(("disabled",)))
        self.assertEqual(len(self.store.writes), 1)

    def test_navigation_inside_publication_retains_unverified_outcome(self):
        self._launch()
        view = self._ready_save()
        loads_at_publication = []

        def publish_then_navigate(snapshot):
            self.store.publish(snapshot)
            loads_at_publication.append(self.store.loads)
            self._navigate("connection")
            self._navigate("memory")  # The interrupted turn still owns the writer.
            return windows_snapshot_store.WindowsSnapshotStoreStatus.OK

        self.store.write_hook = publish_then_navigate
        self._review(view, lambda modal: modal.confirm.invoke())
        self.assertEqual(self.app._active_view.winfo_name(), "connection_view")
        self.assertFalse(view.winfo_exists())
        self.assertIsNone(self.memory._tenure)
        self.assertEqual(loads_at_publication, [self.store.loads])
        self.assertEqual(len(self.store.writes), 1)
        reopened = self._open()
        self.assertIn("outcome uncertain", reopened.status.cget("text"))
        self.assertTrue(reopened.review_buttons[Operation.SAVE].instate(("disabled",)))

    def _launch_journaled(self):
        native = self.fixture = _DualFilesystem()
        self.addCleanup(self.assertFalse, native.handles)
        self.addCleanup(self.assertFalse, native.writers)
        self.namespace = native.identity_now.namespace
        self.resolved_namespace = self.namespace
        dpapi = _journal._protection._dpapi
        self.enterContext(mock.patch.object(dpapi, "resolve_current_windows_memory_owner_v1",
                                          side_effect=lambda: _resolved(self.namespace)))
        self.enterContext(mock.patch.object(dpapi, "_WindowsDpapi", return_value=_FakeDpapi()))
        self.transaction = _Port(native)
        _journal._provision(native, self.namespace)
        self.trace = []
        self.interrupt_effect = False
        self.interrupt_intent = False
        operate = _fs._operate

        def trace_snapshot(native, *args, **kwargs):
            result = operate(native, *args, **kwargs)
            if not kwargs:
                self.trace.append("load")
            else:
                self.trace.append("create" if kwargs.get("create") else "update")
                if self.interrupt_effect:
                    self.interrupt_effect = False
                    raise OSError("Synthetic interruption after the snapshot effect")
            return result

        def trace_journal(turn, encoded, *, expected_revision):
            result = _fixture_ack(turn, encoded, expected_revision=expected_revision)
            stage = decode_mutation_journal_v1(encoded, owner_namespace=self.namespace).audit.stage
            self.trace.append(stage)
            if self.interrupt_intent and stage is Stage.INTENT:
                self.interrupt_intent = False
                raise OSError("Synthetic lost acknowledgement after the intent")
            return result

        self.enterContext(mock.patch.object(_fs, "_operate", new=trace_snapshot))
        self.enterContext(mock.patch.object(_journal._Turn, "publish", new=trace_journal))
        self._launch_transaction()

    def _launch_transaction(self):
        def compose(root, *, is_idle):
            return _IsolatedJournaledMemoryApplication(
                root, is_idle=is_idle, transaction=self.transaction,
                resolve_owner=lambda: _resolved(self.resolved_namespace),
            )

        with mock.patch.object(application, "_create_memory_application", new=compose):
            self._launch(synthetic=False)

    @staticmethod
    def _desktop_event(widget):
        # Tcl can emulate the event fields delivered by the desktop. This
        # exercises the real bindings and is no proof of physical input.
        widget.event_generate("<ButtonPress-1>", x=4, y=4, time=100)
        widget.event_generate("<ButtonRelease-1>", x=4, y=4, time=101)

    def _journal_review(self, view, button, action):
        self._review(view, action, trigger=lambda: self._desktop_event(button))

    def _journal_ready_save(self):
        view = self._open()
        self._desktop_event(view.inspect_button)
        self.assertIsNotNone(view.inspection)
        view.entry.insert(0, _TEXT)
        return view

    def _interrupted_save(self):
        view = self._journal_ready_save()
        self.interrupt_effect = True
        self._journal_review(view, view.review_buttons[Operation.SAVE],
                             lambda modal: self._desktop_event(modal.confirm))
        self.assertIn("outcome uncertain", view.status.cget("text"))
        self.assertEqual(self.trace[-3:], [Stage.INTENT, "load", "create"])
        pending = _state(self.transaction, self.namespace)
        self.assertIs(pending.audit.stage, Stage.INTENT)
        return view, pending

    def test_journal_root_routes_exact_save_and_correct_through_transaction(self):
        self._launch_journaled()
        view = self._open()
        view.inspect_button.invoke()
        self.host._run(view, Operation.INSPECT)
        self.assertIsNone(self.memory._admit(Operation.INSPECT))
        self.assertIs(self.host._owner.reconcile().status, Status.REFUSED)
        self.assertEqual(self.trace, [])
        self._desktop_event(view.inspect_button)
        self.assertEqual(self.trace, ["load"])
        view.entry.insert(0, _TEXT)

        def confirm(modal):
            modal.confirm.invoke()
            self.host._select(modal, True)
            self.assertIsNone(modal.choice)
            self.assertNotIn(Stage.INTENT, self.trace)
            self._desktop_event(modal.confirm)

        self._journal_review(view, view.review_buttons[Operation.SAVE], confirm)
        self.assertEqual(self.trace[-5:], [Stage.INTENT, "load", "create", "load", Stage.APPLIED])
        self.assertIn("verified by local readback", view.status.cget("text"))
        self._desktop_event(view.inspect_button)
        self.assertEqual(view.inspection.snapshot.records[0].text, _TEXT)
        revision = view.inspection.snapshot_revision
        view.records.selection_set(0)
        view.records.event_generate("<<ListboxSelect>>")
        corrected = "Synthetic correction"
        view.entry.insert(0, corrected)

        def confirm_correction(modal):
            self.assertEqual(modal.preview.snapshot_revision, revision)
            self.assertEqual(modal.preview.proposed_text, corrected)
            self._desktop_event(modal.confirm)

        self._journal_review(view, view.review_buttons[Operation.CORRECT], confirm_correction)
        self.assertEqual(self.trace[-5:], [Stage.INTENT, "load", "update", "load", Stage.APPLIED])
        self._desktop_event(view.inspect_button)
        self.assertEqual(view.inspection.snapshot.records[0].text, corrected)
        self.assertEqual(_state(self.transaction, self.namespace).revision, 4)

    def test_journal_permission_denial_and_review_expiry_never_publish(self):
        self._launch_journaled()
        view = self._journal_ready_save()
        permissions = self.memory._local._permissions
        permissions.revoke("memory.local.save")
        trace = self.trace[:]
        with mock.patch.object(self.transaction, "guard", wraps=self.transaction.guard) as guard:
            self._desktop_event(view.review_buttons[Operation.SAVE])
            guard.assert_not_called()
        self.assertFalse(view.winfo_exists())
        self.assertEqual(self.trace, trace)
        permissions.grant("memory.local.save")
        self._navigate("conversation")
        view = self._journal_ready_save()
        now = 100

        def late(modal):
            nonlocal now
            now += _REVIEW_NS
            self._desktop_event(modal.confirm)
            self.assertIsNone(modal.choice)

        with mock.patch.object(self.host, "_clock", new=lambda: now):
            self._journal_review(view, view.review_buttons[Operation.SAVE], late)
        self.assertIn("expired", view.status.cget("text"))
        self.assertEqual(_state(self.transaction, self.namespace).revision, 0)
        self.assertNotIn("create", self.trace)
        self.assertNotIn("update", self.trace)

    def test_journal_recovery_is_separately_admitted_after_new_window_tenure(self):
        self._launch_journaled()
        _, pending = self._interrupted_save()
        old_tenure = self.memory._tenure
        trace = self.trace[:]
        self._navigate("conversation")
        view = self._open()
        self.assertIsNot(self.memory._tenure, old_tenure)
        view.reconcile_button.invoke()
        self.assertEqual(self.trace, trace)
        # The two recovery grants are independent of inspect and the original mutation.
        permissions = self.memory._local._permissions
        permissions.revoke("memory.local.inspect")
        permissions.revoke("memory.local.save")

        def confirm_recovery(modal):
            self.assertEqual(self.trace, trace)
            self.assertFalse(self.fixture.writers)
            self.assertEqual(modal.preview.operation_id, pending.audit.operation_id)
            self.assertIs(modal.preview.operation, Operation.SAVE)
            self.assertIn(pending.audit.operation_id, modal.text.get("1.0", "end-1c"))
            self.assertIsNone(self.host.admitted_reconciliation_owner(
                Operation.SAVE, operation_id=pending.audit.operation_id))
            self.assertIs(self.host._owner.reconcile().status, Status.REFUSED)
            modal.confirm.invoke()
            self.assertIsNone(modal.choice)
            self._desktop_event(modal.confirm)

        self._journal_review(view, view.reconcile_button, confirm_recovery)
        self.assertEqual(self.trace, trace + ["load", Stage.TARGET_OBSERVED])
        self.assertIn("intended snapshot", view.status.cget("text"))
        terminal = _state(self.transaction, self.namespace)
        self.assertEqual(terminal.audit.operation_id, pending.audit.operation_id)
        self.assertIs(terminal.audit.stage, Stage.TARGET_OBSERVED)
        self.assertIsNone(terminal.evidence)

    def test_journal_fresh_root_discovers_prior_only_on_explicit_recovery_review(self):
        self._launch_journaled()
        view = self._journal_ready_save()
        self.interrupt_intent = True
        self._journal_review(view, view.review_buttons[Operation.SAVE],
                             lambda modal: self._desktop_event(modal.confirm))
        pending = _state(self.transaction, self.namespace)
        self.assertIs(pending.audit.stage, Stage.INTENT)
        trace = self.trace[:]
        self.app.close()
        self.app = None
        self._new_root()
        self.transaction = _Port(self.fixture)
        self._launch_transaction()
        view = self._open()
        self.assertIsNone(self.host._owner._journal_attempt)
        self.assertEqual(self.trace, trace)

        def read_prior(modal):
            self.assertEqual(self.trace, trace)
            self.assertEqual(modal.preview.operation_id, pending.audit.operation_id)
            self.assertIsNone(modal.preview.snapshot_revision)
            self._desktop_event(modal.confirm)

        self._journal_review(view, view.reconcile_button, read_prior)
        self.assertEqual(self.trace, trace + ["load", Stage.PRIOR_OBSERVED])
        self.assertIn("prior snapshot", view.status.cget("text"))
        self.assertNotIn("create", self.trace)
        self.assertNotIn("update", self.trace)

    def test_journal_recovery_denial_and_owner_change_leave_pending_state(self):
        self._launch_journaled()
        view, pending = self._interrupted_save()
        trace = self.trace[:]
        permissions = self.memory._local._permissions
        permissions.revoke("memory.local.recovery.review")
        with mock.patch.object(self.transaction, "guard", wraps=self.transaction.guard) as guard:
            self._desktop_event(view.reconcile_button)
            guard.assert_not_called()
        self.assertFalse(view.winfo_exists())
        self.assertEqual(self.trace, trace)
        permissions.grant("memory.local.recovery.review")
        permissions.revoke("memory.local.recovery.readback.save")
        view = self._open()
        self._desktop_event(view.reconcile_button)
        self.assertFalse(view.winfo_exists())
        self.assertEqual(self.trace, trace)
        permissions.grant("memory.local.recovery.readback.save")
        view = self._open()

        def change_owner(modal):
            self.resolved_namespace = _OTHER
            self._desktop_event(modal.confirm)
            self.assertIsNone(modal.choice)

        self._journal_review(view, view.reconcile_button, change_owner)
        self.assertFalse(view.winfo_exists())
        self.assertEqual(self.trace, trace)
        self.assertEqual(_state(self.transaction, self.namespace), pending)

    def test_journal_recovery_refuses_a_changed_slot_under_the_execution_guard(self):
        self._launch_journaled()
        view, pending = self._interrupted_save()
        other, other_host = _owner(_Port(self.fixture), self.namespace)
        other_host.recovery = lambda operation, identity: (
            other_host.identity if operation is Operation.SAVE and identity == pending.audit.operation_id
            else None
        )
        traces = []

        def concurrent_recovery(modal):
            self.assertIs(other.reconcile().status, Status.TARGET_OBSERVED)
            traces.append(self.trace[:])
            self._desktop_event(modal.confirm)

        self._journal_review(view, view.reconcile_button, concurrent_recovery)
        self.assertEqual(traces, [self.trace])
        self.assertTrue(self.host._uncertain)
        self.assertEqual(self.trace.count("create"), 1)
        self.assertEqual(self.trace.count(Stage.TARGET_OBSERVED), 1)

    def _launch_native_candidate(self, *, production_binding=False):
        if not _NATIVE:
            self.skipTest("requires opt-in isolated Windows NTFS transaction fixture")
        stack = self.enterContext(ExitStack())
        fixture = self.fixture = _NativeTransactionFixture(stack)
        self.namespace = fixture.owner.namespace
        stack.enter_context(mock.patch.object(native_journal, "_production_memory_release_qualified",
                                              return_value=True))
        if production_binding:
            stack.enter_context(mock.patch.object(_fs._WindowsNative, "known_folder",
                                                  return_value=fixture.fixture_path))
        else:
            # Bind the same candidate implementation to the fixture's native
            # account and scratch directory for exact cleanup tracking.
            self.transaction = _Port._for_isolated_candidate(fixture.candidate(stack))
            stack.enter_context(mock.patch.object(_Port, "_for_production_candidate",
                                                  return_value=self.transaction))
        self._launch(synthetic=False)
        self.assertIsNone(self.memory._ports)

    def _confirm(self, modal):
        self._desktop_event(modal.confirm)

    def _confirm_setup(self, view):
        self._journal_review(view, view.setup_button, self._confirm)
        self.assertIn("setup verified", view.status.cget("text"))
        self.assertEqual(_state(self.transaction, self.namespace).revision, 0)

    def _launch_isolated_activation(self):
        if not _NATIVE:
            self.skipTest("requires opt-in isolated Windows NTFS transaction fixture")
        stack = self.enterContext(ExitStack())
        self.fixture = _NativeTransactionFixture(stack)
        self.namespace = self.fixture.owner.namespace
        self.transaction = _Port._for_isolated_candidate(self.fixture.candidate(stack))
        stack.enter_context(mock.patch.object(_ReleaseCandidateMemoryApplication, "_open_candidate",
                                              return_value=self.transaction))
        self.assertIs(native_journal._production_memory_release_qualified(), False)
        with mock.patch.object(application, "_create_memory_application",
                               side_effect=_ReleaseCandidateMemoryApplication):
            self._launch(synthetic=False)
        self.assertIsNone(self.memory._ports)
        pane = self._open()
        self._confirm_setup(pane)
        return pane

    def _revoke_during_window_identity(self, pane, command):
        sampled = []
        window_id = pane.winfo_id

        def stale_window_id():
            result = window_id()
            turn = self.host._turn
            self.assertIsNone(turn.refusal)
            # Reentrant Memory dispatch revokes the current turn without
            # destroying the widget or changing its still-valid window ID.
            self.host._run(pane, Operation.INSPECT)
            self.assertIsNotNone(turn.refusal)
            sampled.append(result)
            return result

        with mock.patch.object(pane, "winfo_id", side_effect=stale_window_id):
            try:
                return command()
            finally:
                self.assertEqual(sampled, [self.memory._window_id])

    def test_isolated_activation_read_refuses_revocation_during_last_window_query(self):
        pane = self._launch_isolated_activation()
        load = self.memory.load
        initial = self.fixture.created.copy()
        with mock.patch.object(self.memory, "load", side_effect=lambda:
                               self._revoke_during_window_identity(pane, load)) as read, \
                mock.patch.object(self.transaction, "guard", wraps=self.transaction.guard) as guard:
            self._desktop_event(pane.inspect_button)
            read.assert_called_once_with()
            guard.assert_not_called()
        self.assertIsNone(pane.inspection)
        self.assertEqual(self.fixture.created, initial)
        self._desktop_event(pane.inspect_button)
        self.assertIsNotNone(pane.inspection)

    def test_isolated_activation_save_leaves_intent_after_revocation_during_last_window_query(self):
        pane = self._launch_isolated_activation()
        self._desktop_event(pane.inspect_button)
        pane.entry.insert(0, _TEXT)
        create = self.memory.create
        with mock.patch.object(self.memory, "create", side_effect=lambda snapshot:
                               self._revoke_during_window_identity(pane, lambda: create(snapshot))) as save, \
                mock.patch.object(self.transaction, "create", wraps=self.transaction.create) as write:
            self._journal_review(pane, pane.review_buttons[Operation.SAVE], self._confirm)
            save.assert_called_once()
            write.assert_not_called()
        pending = _state(self.transaction, self.namespace)
        self.assertIs(pending.audit.stage, Stage.INTENT)
        self.assertIs(self.transaction.load().status, _fs.WindowsSnapshotStoreStatus.MISSING)
        self._journal_review(pane, pane.reconcile_button, self._confirm)
        self.assertEqual(_state(self.transaction, self.namespace), pending.finish(Stage.PRIOR_OBSERVED))
        self.assertIs(self.transaction.load().status, _fs.WindowsSnapshotStoreStatus.MISSING)

    def test_native_candidate_explicit_setup_and_all_management_operations(self):
        self._launch_native_candidate()
        view = self._open()
        view.setup_button.invoke()
        self.host._run(view, Operation.INSPECT, provisioning=True)
        self.assertIsNone(self.memory._ports)
        self._desktop_event(view.inspect_button)
        self.assertIsNone(view.inspection)
        self.assertFalse(self.fixture.created)

        def cancel(modal):
            self.assertIn("empty mutation journal", modal.display)
            self.assertEqual(modal.preview.owner_namespace, self.namespace)
            modal.confirm.invoke()
            self.host._select(modal, True)
            self.assertIsNone(modal.choice)
            self.assertFalse(self.fixture.created)
            modal.cancel.invoke()

        self._journal_review(view, view.setup_button, cancel)
        self.assertFalse(self.fixture.created)
        permissions = self.memory._local._permissions
        permissions.revoke("memory.local.provision")
        self._desktop_event(view.setup_button)
        self.assertFalse(view.winfo_exists())
        self.assertFalse(self.fixture.created)
        permissions.grant("memory.local.provision")
        view = self._open()
        self._confirm_setup(view)
        self.assertTrue(all(scope == native_journal._DIRECTORY for scope, _ in self.fixture.created))
        initial = self.fixture.created.copy()
        self._desktop_event(view.setup_button)
        self.assertIn("already set up", view.status.cget("text"))
        self.assertEqual(self.fixture.created, initial)

        for operation, text, expected in (
            (Operation.SAVE, _TEXT, (_TEXT,)),
            (Operation.CORRECT, "Synthetic correction", ("Synthetic correction",)),
            (Operation.REMOVE, "", ()),
            (Operation.SAVE, _TEXT, (_TEXT,)),
            (Operation.CLEAR, "", ()),
        ):
            with self.subTest(operation=operation):
                self._desktop_event(view.inspect_button)
                if operation in (Operation.CORRECT, Operation.REMOVE):
                    view.records.selection_set(0)
                    view.records.event_generate("<<ListboxSelect>>")
                if text:
                    view.entry.insert(0, text)
                self._journal_review(view, view.review_buttons[operation], self._confirm)
                self.assertIn("verified by local readback", view.status.cget("text"))
                self._desktop_event(view.inspect_button)
                self.assertEqual(tuple(record.text for record in view.inspection.snapshot.records),
                                 expected)
        self.assertEqual(_state(self.transaction, self.namespace).revision, 10)

    def test_native_candidate_leaves_interrupted_setup_in_place(self):
        self._launch_native_candidate()
        view = self._open()

        def interrupt(step):
            if step == "directory-created":
                raise OSError("fixture interrupted after create-only directory")

        self.fixture.phase = "initial"
        self.fixture.checkpoint = interrupt
        self._journal_review(view, view.setup_button, self._confirm)
        self.assertIn("setup could not be verified", view.status.cget("text"))
        partial = self.fixture.created.copy()
        self.assertEqual(set(partial), {(native_journal._DIRECTORY, "-")})
        self.fixture.checkpoint = None
        self._desktop_event(view.setup_button)
        self.assertIn("Existing or uncertain custody", view.status.cget("text"))
        self.assertIsNone(self.host._modal)
        self.assertEqual(self.fixture.created, partial)

    def test_native_candidate_recovers_operation_id_without_snapshot_write(self):
        self._launch_native_candidate()
        view = self._open()
        self._confirm_setup(view)
        self._desktop_event(view.inspect_button)
        view.entry.insert(0, _TEXT)

        def lose_intent_ack(modal):
            self.fixture.journal_destination_read = False
            self.fixture.fail_journal_reopen = self.fixture.snapshot_read_only = True
            self._confirm(modal)

        self._journal_review(view, view.review_buttons[Operation.SAVE], lose_intent_ack)
        self.assertIn("outcome uncertain", view.status.cget("text"))
        self.fixture.fail_journal_reopen = False
        pending = _state(self.transaction, self.namespace)
        self.assertIs(pending.audit.stage, Stage.INTENT)
        self.assertIs(self.transaction.load().status, _fs.WindowsSnapshotStoreStatus.MISSING)
        self._navigate("conversation")
        view = self._open()

        def recover(modal):
            self.assertEqual(modal.preview.operation_id, pending.audit.operation_id)
            self.assertIn(pending.audit.operation_id, modal.display)
            modal.confirm.invoke()
            self.assertIsNone(modal.choice)
            self._confirm(modal)

        self._journal_review(view, view.reconcile_button, recover)
        self.assertIn("prior snapshot", view.status.cget("text"))
        observed = _state(self.transaction, self.namespace)
        self.assertEqual(observed, pending.finish(Stage.PRIOR_OBSERVED))
        self.assertTrue(all(scope == native_journal._DIRECTORY for scope, _ in self.fixture.created))

    def test_native_candidate_refuses_changed_windows_session_during_setup(self):
        self._launch_native_candidate(production_binding=True)
        view = self._open()

        def changed_session(modal):
            native = self.memory._ports._native
            self.assertIs(type(native), native_journal._ProductionNative)
            with mock.patch.object(native, "_sample_session", return_value=()):
                self._confirm(modal)
            self.assertIsNone(modal.choice)
            self.assertTrue(native._lost)

        self._journal_review(view, view.setup_button, changed_session)
        self.assertFalse(view.winfo_exists())
        self.assertIsNone(self.memory._tenure)
        checker = self.fixture.candidate(self.enterContext(ExitStack()))
        self.assertIsNotNone(native_journal._probe_provisioning(checker, self.namespace))
