"""Operation policy and root-local receipt behavior without desktop or storage."""

from types import SimpleNamespace
import unittest

from nayeon.desktop_alpha.memory_local_admission import (
    _DISCOVER_RECOVERY,
    _PROVISION,
    _REVIEW_PROVISIONING,
    _LocalMemoryAdmission,
    _PRESS_NS,
    _ProvisioningReview,
    _RecoveryReview,
)
from nayeon.memory.management_owner import MemoryManagementOperation as Operation
from nayeon.memory.mutation_journal import MutationJournalV1
from nayeon.memory.windows_mutation_journal import _ProvisioningTarget
from nayeon.policy.service import PolicyAction, PolicyService


class _Control:
    """Minimal binding receiver for deterministic receipt tests."""

    def __init__(self, root):
        self._root = lambda: root
        self.callbacks = {}
        self.focus = None

    def bind(self, sequence, callback, **_):
        self.callbacks[sequence] = callback

    def emit(self, sequence, **fields):
        event = dict(widget=self, time=10, send_event=False, x=4, y=4)
        event.update(fields)
        self.callbacks[sequence](SimpleNamespace(**event))

    def winfo_viewable(self):
        return True

    winfo_width = winfo_height = lambda self: 30

    def instate(self, _):
        return True

    def focus_set(self):
        self.focus = self

    def focus_get(self):
        return self.focus


class PersonalMemoryLocalAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root = object()
        self.now = 100
        self.local = _LocalMemoryAdmission(self.root, clock=lambda: self.now)

    def test_policy_permissions_are_exact_and_recovery_is_independent(self):
        namespace = "1" * 32
        journal = MutationJournalV1(namespace)
        save = _RecoveryReview(namespace, Operation.SAVE, "2" * 32, None, journal)
        correct = _RecoveryReview(namespace, Operation.CORRECT, "3" * 32, None, journal)
        self.assertTrue(self.local.permits(Operation.SAVE))
        self.assertFalse(self.local.permits("save"))
        self.assertTrue(self.local.permits(_DISCOVER_RECOVERY))
        self.local._permissions.revoke("memory.local.save")
        self.assertFalse(self.local.permits(Operation.SAVE))
        self.assertTrue(self.local.permits(save))
        self.local._permissions.revoke("memory.local.recovery.readback.save")
        self.assertFalse(self.local.permits(save))
        self.assertTrue(self.local.permits(correct))
        self.assertTrue(self.local.permits(Operation.INSPECT))
        self.local._policy = PolicyService(self.local._permissions, {"memory.local.recovery.review"})
        self.assertFalse(self.local.permits(_DISCOVER_RECOVERY))
        self.assertTrue(self.local.permits(correct))

    def test_receipt_is_burned_on_mismatch_and_expires_outside_dispatch(self):
        button, other = _Control(self.root), _Control(self.root)
        events = []

        def receive(receipt):
            events.append(receipt)
            self.assertFalse(self.local.consume(receipt, other))
            self.assertFalse(self.local.consume(receipt, button))

        self.local.bind(button, receive)
        button.emit("<ButtonPress-1>")
        button.emit("<ButtonRelease-1>")
        self.assertEqual(len(events), 1)
        self.local.bind(other, events.append)
        other.emit("<ButtonPress-1>")
        other.emit("<ButtonRelease-1>")
        self.assertEqual(len(events), 2)
        self.assertFalse(self.local.consume(events[-1], other))
        with self.assertRaises(ValueError):
            self.local.bind(_Control(object()), events.append)

    def test_setup_requires_its_own_permission_and_confirmation_policy(self):
        review = _ProvisioningReview("1" * 32, _ProvisioningTarget(1, bytes(16)))
        self.assertIs(self.local._policy.evaluate(_PROVISION).action, PolicyAction.CONFIRM)
        self.assertTrue(self.local.permits(_REVIEW_PROVISIONING))
        self.assertTrue(self.local.permits(review))
        self.assertFalse(self.local.permits("provision"))
        self.local._permissions.revoke("memory.local.provision")
        self.assertFalse(self.local.permits(_REVIEW_PROVISIONING))
        self.assertFalse(self.local.permits(review))
        self.assertTrue(self.local.permits(Operation.INSPECT))
        self.local._permissions.grant("memory.local.provision")
        self.local._policy = PolicyService(self.local._permissions, {"memory.local.provision"})
        self.assertFalse(self.local.permits(review))
        self.assertTrue(self.local.permits(_DISCOVER_RECOVERY))

    def test_marked_unmatched_expired_and_retired_events_cannot_activate(self):
        button = _Control(self.root)
        received = []
        self.local.bind(button, received.append)
        button.emit("<ButtonRelease-1>")
        button.emit("<ButtonPress-1>", send_event=True)
        button.emit("<ButtonRelease-1>")
        button.emit("<ButtonPress-1>")
        self.now += _PRESS_NS
        button.emit("<ButtonRelease-1>")
        button.emit("<ButtonPress-1>")
        button.emit("<ButtonRelease-1>", time=9)
        button.emit("<ButtonPress-1>")
        button.emit("<Unmap>")
        button.emit("<ButtonRelease-1>")
        self.assertEqual(received, [])
        button.emit("<ButtonPress-1>")
        button.emit("<ButtonRelease-1>")
        button.emit("<ButtonRelease-1>")
        self.assertEqual(len(received), 1)
