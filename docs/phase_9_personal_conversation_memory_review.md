# Phase 9 Personal v1 conversational Memory candidate

8 December 2026. OM v3.0 coordinated implementation. Published baseline
`72fc168f9eb415de4883fb95b06f67b25439699a`, tree
`6e560af7ea9b831db7513e0be0257850e585c392`, sole parent
`2f04cf16385e8bbe0ab15c840791c033be78b8cd`, on
`personal-memory-offline-development-20261127`. The handoff records
3,455 original closed-gate passes and 686 distinct revocation-checkpoint passes.
Those counts apply to the published checkpoints. The Phase 8 context file is stale.

## Open Failures & Prior-Issues Review

| Issue and impact | Cause and evidence | Repair and closure evidence | Disposition |
| --- | --- | --- | --- |
| Phase 9 retrieval architecture HOLD, material | Offline composition ranked caller-supplied snapshots. Management read and mutation authority supplied no legitimate route into Conversation. The local session accepted one literal draft. | Separate root-owned read and use capabilities, exact desktop review, guarded reread, and typed handoff into the existing claimed submission. Synthetic and native tests exercise that path. | GO for the authorized bounded implementation. Runtime qualification and production remain HOLD. |
| Late revocation on the Windows management path, material | The checkpoint diff and canaries show that native/Tk queries could return evidence for an ended tenure. The published six-file repair binds the returned evidence to the active access, root and turn. | Existing management repair is preserved. This batch rechecks creator, pane, session, turn, policy and review after Tk. It verifies native owner/custody after the last Tk check and before the handoff. Tests exercise reentrant reads, stale IDs, expiry, reset and retired panes. | Published evidence applies to management. The new Conversation path awaits host validation. |
| Local review, reply and provider-draft invalidation, material | Earlier Phase 8 work documented stale publication, reset and teardown across reentrant Tcl calls. The current app shares that view and submission lifecycle. | Memory revocation participates in those lifecycle boundaries. The authorized save goes through the existing claimed offline submission and reply invalidation. It uses the existing request-review cleanup before it can commit. Effects and draft tests inspect the actual recipient. | Affected host suites and independent review are pending. |
| Historical verifier drift, material | A wider live checkout breaks earlier literal byte and topology assumptions. Admitting arbitrary descendants would remove the proof those controls provide. | Old verifier bodies and published prefixes survive. Causal test fixtures load changed historical bytes from authenticated objects and mask only the exact additions belonging to later envelopes. Live verification binds all three supported successor topologies to the published tree and pins. | All scope-integrity cases passed before the Tk repair. Rerun against the repinned candidate. |
| Conversation Tk root retained after module teardown, material | The host log confirms a teardown error after the individual tests. Source tracing identifies a `StringVar`-owned Tcl command that can retain the pane and root after native widget destruction. This intersects historical 831-TK-ASYNCDELETE creator-thread cleanup. | The pane's Destroy binding unregisters its exact draft trace. The new Windows regression checks both the trace and its Tcl command across navigation and external root destruction. The existing module teardown still checks every root. | HOLD for host reproduction, focused rerun and independent review. |
| Authoritative Python unavailable, qualification blocker | PowerShell could not invoke the named host Python. Direct lookup reported access denied. | Keep the checkout free of bytecode and run the commands below on the authorized host. | Sandbox runtime results remain open. Comprehensive independent review is deferred under OM v3.0. |

### Focused Tk failure and reference ownership

Host PID 81528 exited 1 after running 60 cases in 2941.571 seconds. The log
records 59 passing cases, one opt-in native skip and a module teardown error
at line 44. The caught callback error list was empty in the completed cases.
The native opt-in and affected stages did not start. The SHA256 of
`D:\Nayeon\PERSONAL_MEMORY_CONVERSATION_FOCUSED_20261208.log` is
`C6D0392881214C3DD6DAF110104DB61D686ED26E62EC61CDBB85113F91D56ABC`.

`_ConversationMemory.attach` put a `StringVar` on the pane and registered a
write trace. Its Tcl command owns a Python callback that closes over both the
pane and the Memory owner. Those objects lead back to the root through the
widget ancestry and `owner._root`. The pane also owns the variable, leaving
its destructor dependent on breaking that chain. The widget's binding and
button commands retire with their widgets. The variable's command has its own
lifetime. Previously, navigation and close revoked and destroyed the review,
but neither removed the variable trace. Presentation Settings explicitly
removes its own traces during managed destruction.

The root's test error reporter stores exception types. The patched factory's
clock closures, custody hooks and mock side effects may extend the fixture
graph while it is referenced. None is needed for the source chain above. The
failure log contains only the final weakref assertion, with no root identities
or live referrer data. The production-side ownership defect is visible in the
isolated composition's source. The surviving roots and the causal host result
still require runtime confirmation. The repair leaves draft-edit and review
revocation in place and removes the Tcl trace on the pane's actual Destroy
event, including when the application has already detached the panel.

## Authority and acceptance

- The default application composes no Conversation Memory owner or custody. The
  fixed production Memory release gate stays false. A private isolated
  composition gives its creator-thread root the two specifically named local
  capabilities. Management's separate permission table grants neither.
- The root receives one-use widget receipts from matched desktop press and
  release bindings on the current Conversation pane. A Tk button command grants
  no read or use permission. Tk's trusted desktop boundary includes input
  assistive technology and compatible injected desktop events.
- The current ordinary draft supplies a bounded lexical query. Permission and
  policy precede the read. Exact isolated NTFS custody uses the existing
  journal guard and snapshot reader with read-only access. Missing, unauthenticated,
  pending or ambiguous state is refused. Snapshot owner, native identity, journal
  identity and state, snapshot revision, and canonical content digest bind the
  review. The review retains only the bounded eligible excerpts and proof fields.
- The pane displays the exact draft and excerpts with their intended offline
  recipient and use. One explicit confirmation claims that review. The root
  independently reopens custody, validates the full snapshot, and checks both
  permissions, journal and snapshot proof, fresh owner, record expiry, exact
  rendered text and current draft. The participating journal writer guard stays
  held through the exact claimed offline submission. No guard survives a wait
  for human input.
- Cancel, draft edit, reset, normal save, reply start, navigation, unmap, close,
  reentrancy and the 30-second deadline revoke the review. Identity and durable
  state changes are detected on independent reread. There is no background
  watcher. A failed or uncertain readback can never trigger an ordinary save as
  a fallback. A cleanup failure after an already committed local turn blocks
  further retrieval and reports the observed commit accurately.
- The session receives an exact typed tuple of literal untrusted excerpts and
  independently validates its bounds and ordinary-content contract before
  accepting the submission. Its local UI reports acceptance by excerpt count.
  Raw Memory stays out of the transcript, status, provider drafts, audits and
  durable destinations. The ordinary user draft and fixed offline status still
  form the original atomic transcript pair. There is no semantic consumer in
  this session. Giving approved context to a model or provider would require a
  separate interface, specific recipient authorization, and qualification.

## Qualification on the Windows host

Run from the candidate checkout with LF bytes and no bytecode. The native case
uses the existing isolated NTFS fixture contract. The original baseline suite
and prior 686-test qualification are historical evidence and are not requested
for this batch.

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$phase9Python = 'C:\Users\krist\AppData\Local\Python\pythoncore-3.12-64\python.exe'

# Isolate the exact Tcl trace and command after closing a synthetic app.
# The probe works on either candidate and also runs the original root assertion.
@'
import unittest
from tests import test_personal_memory_conversation as memory

class TraceProbe(memory.ConversationMemoryTkTests):
    def runTest(self):
        self._launch()
        draft = self.pane._memory_draft
        ((_, command),) = draft.trace_info()
        self.app.close()
        print("Write traces after close:", len(draft.trace_info()))
        print("Trace command survives close:", bool(self.root.tk.call("info", "commands", command)))

run = unittest.main(defaultTest="TraceProbe.runTest", exit=False)
memory.tearDownModule()
raise SystemExit(not run.result.wasSuccessful())
'@ | & $phase9Python -B -

# Expect zero write traces, no surviving command and zero retained roots.
& $phase9Python -B -m unittest -v tests.test_personal_memory_conversation.ConversationMemoryTkTests.test_pane_retirement_unregisters_the_tcl_draft_callback

# Focused behavior, candidate topologies and authenticated historical replay
& $phase9Python -B -m unittest -v tests.test_personal_memory_conversation tests.test_phase9_conversation_scope_integrity tests.test_phase9_functional_scope_integrity tests.test_phase9_memory_scope_integrity

# Affected local admission, custody contracts, existing Conversation and draft paths
& $phase9Python -B -m unittest -v tests.test_personal_memory_local_admission tests.test_personal_memory_retrieval tests.test_personal_memory_offline_composition tests.test_phase_831_session tests.test_phase_831_workspace tests.test_phase_831_effect_isolation tests.test_phase_833_tk_completion tests.test_phase_834_tk_reply tests.test_phase_836_application_review tests.test_phase_836_tk_request_review tests.test_phase_837_draft_application tests.test_phase_837_draft_tk tests.test_presentation_configuration_view

# Opt in only to a fresh isolated NTFS scratch directory
$phase9Scratch = Join-Path $env:TEMP ('.nayeon-memory-native-fixtures-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $phase9Scratch
$env:NAYEON_MEMORY_NATIVE_FIXTURE_BASE = $phase9Scratch
$env:NAYEON_MEMORY_TRANSACTION_NATIVE_FIXTURE = '1'
& $phase9Python -B -m unittest -v tests.test_personal_memory_conversation.ConversationMemoryTkTests.test_native_isolated_readback_consumes_and_leaves_custody_unchanged

# Syntax compilation with a scratch bytecode location outside the checkout
$env:PYTHONPYCACHEPREFIX = Join-Path $phase9Scratch 'compile-cache'
& $phase9Python -B -m compileall -q nayeon tests
git diff --check
```

Production release remains **HOLD**. Real-key and provider qualification are
**NO-GO**. This candidate has no seal or independent release review.
