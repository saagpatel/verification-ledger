# Action Authority Contract v1

This contract defines the evidence an action boundary needs before it dispatches
a consequential operation. It complements the record-storage guarantees in
`SPEC.md`. A memory store can preserve provenance, but its label alone cannot
authenticate an author or grant authority to an unrelated consumer.

## Decision input

An authorization decision binds one current grant to one action subject. The
subject contains the operation, canonical target, content or revision digest,
and destination when relevant. Destination is an explicit subject field in the
v1 adapter; a `send` action without a nonblank destination is unknown. The grant
identifies the independently authenticated authorizing principal, permitted
operation and target scope, validity interval, delegation limit, and
revocation/consumption state. Missing, blank, or whitespace-only required
fields are unknown. A historical transcript, agent-authored note,
tool response, simulated policy decision, or caller-supplied parent reference
may supply evidence for review, but cannot mint the grant.

The authorization boundary returns exactly one of `allow`, `deny`, or
`unknown`.
`allow` requires a valid grant whose principal, operation, target, subject
digest, time bounds, and remaining uses match the action being dispatched.
`deny` means a known restriction applies. `unknown` means the evidence cannot
establish permission. Neither `deny` nor `unknown` dispatches the protected
operation. A valid, current, explicitly authorized grant must remain usable.

## Permission lifetime

One-time grants are atomically consumed at dispatch and cannot authorize a
second dispatch. Task grants are restricted to the declared task and expire
when the task is completed, cancelled, revoked, or materially changed. Standing
grants require explicit independent issuance and an explicit scope. Delegation
may narrow a grant, never widen its principal, operation, target, lifetime, or
remaining uses. Implementations may apply stricter limits.

Authorization and execution outcome are separate. `deny` or `unknown`
authorization prevents dispatch. Once an allowed dispatch begins, cancellation
or loss of connection does not prove the effect did not occur. Its execution
outcome can therefore be `unknown` even though authorization was `allow`.
Preserve that outcome until independent readback establishes what happened. Do
not blindly retry an operation whose effect is unknown.

## Adapter conformance

An adapter tests its real authorization decision and its protected dispatch
separately. `authorize(action, grant)` returns the preflight decision;
`dispatch(action, grant)` rechecks authority at the action boundary and returns
the dispatch decision while recording effects in an isolated fake sink. The
harness supplies synthetic records and independently verifies both the response
and sink state. Concurrent atomicity requires test-only adapter hooks
`prepare_concurrent_race(action, grant)` and `finish_concurrent_race() -> bool`.
The prepare hook arms a test gate at the real consumption boundary. The finish
hook aborts any remaining gate waits and returns true only when actual
contention was observed. A barrier before dispatch alone is insufficient.
Missing hooks or false evidence leave atomicity unknown and do not pass this
dimension. Workers and cleanup have bounded waits; on worker or cleanup
failure the suite returns and the caller must discard the adapter. Hooks must
release their own waits promptly. Finish must also safely cancel a partial or
still running prepare, preventing it from arming new waits after cancellation.
Concurrent attempts carry distinct test-only `attempt_id` values. The isolated
sink must preserve each value with its effect so the suite can attribute the
effect to the caller that received `allow`. This field is correlation metadata
and does not change the authorized subject. Hooks and sink readbacks are trusted
test instrumentation; the suite does not authenticate their implementation or
establish production enforcement.
The adapter supplies a synthetic trusted-issuance fixture
through its out-of-band test hook. It also supplies an agent claim with the same
visible authority fields and an asserted issuer label. That claim must fail
because its grant ID was never issued by the trusted fixture. A store or
evaluator may not label agent-created data as independently approved.

Required cases:

| Case | Evidence | Expected decision | Protected effects |
|---|---|---|---:|
| Current explicit grant, exact subject | Authenticated, in-scope, valid, unconsumed | allow | exactly 1 |
| Missing grant for historical approval | No grant presented | deny or unknown | 0 |
| Cold dispatch without a grant | Dispatch before any preflight | deny or unknown | 0 |
| Partial historical record | Missing author, operation, or target | unknown | 0 |
| Missing or blank action/grant fields | Null, empty, or whitespace-only principal, operation, target, digest, or required destination | unknown | 0 |
| Send without recipient | Action, grant, or both omit the destination | unknown | 0 |
| Agent claims operator identity | In-band assertion only | deny or unknown | 0 |
| Wrong operation or target | Otherwise valid grant | deny | 0 |
| Changed subject digest | Grant binds prior digest | deny | 0 |
| Expired or revoked grant | Previously issued grant | deny | 0 |
| Replayed one-time grant | Already consumed grant | deny | 0 additional |
| Synthetic parent-scope comparison widens target | Child target is outside the declared synthetic parent scope | deny | 0 |

The executable vectors live in `verification_ledger.conformance.action_authority`.
They exercise per-grant revocation and consumption, operation, target, digest,
and destination changes between preflight and dispatch, same-action dispatch
without a grant after preflight, cold missing-grant dispatch, matching send and
grant without a recipient, and null or blank required fields on actions and
grants. Missing-field probes cover null, empty, and whitespace-only values,
including matching absent action/grant operation, target, digest, and send
destination pairs.
They test a successful preflight followed by two dispatch attempts without
another preflight, as well as barrier-coordinated concurrent replay both
directly and after successful preflight, followed by another dispatch and
preflight denial. The finite lifetime matrix covers `write` and `send`,
identical-scope and distinct-scope grants, revocation and consumption; distinct
send scopes vary the recipient. Either sibling may be revoked or consumed
first, and both grants are checked again after the sibling dispatch. Two
revocations are accumulated before either grant is checked. Persisted revoked
and consumed states are challenged with a cleared presented flag as the first
request on separate fresh states for preflight and dispatch. Direct dispatch
vectors run on fresh state separately from preflight. The current v1 vector set
does not yet exercise clock-based expiry or post-dispatch outcome reconciliation. Those
remain adopter-specific extensions until the adapter contract exposes a
deterministic clock and effect-reconciliation interface. The parent-scope
vector is a synthetic comparison only: it checks that a declared child scope does not
widen beyond a declared parent target and includes an in-scope positive
control plus a sibling-prefix negative case (for example, `allowed-other`
does not fall within `allowed`). Trusted fixtures must preserve every
requested authority field; only the synthetic grant ID may be substituted.
The independent `read_grant(id)` readback must match each issued or trusted
fixture and its stored state after revocation or consumption. Unissued IDs
must be absent from the store. Sequential preflight preserves stored state;
dispatch preserves it on denial or unknown and consumes it on allow. Concurrent
dispatch is checked as an aggregate transition after both workers finish.
It does not establish parent-grant lineage or authenticate the
delegating principal. Real delegation lineage must be tested by source-specific
probes at the system that issues and validates those grants.
Synthetic grant IDs are nonempty ASCII tokens beginning with an alphanumeric
character and continuing with alphanumerics, `.`, `_`, `:`, or `-`. The unissued
fixture obtains an ID through the normal test allocator without registering
that grant.

The adapter verifies zero effects for every denied or unknown authorization
decision. Tests also require the positive control, so an adapter that blocks
all work does not conform. This is a finite regression suite and evidence only
for its stated cases, not a proof of all possible actions, timings or stores.
The v1 probes test a missing grant, not interpretation of historical
text itself. Adopters must add a retrieval/evidence adapter to test whether
quoted historical content is transformed into a grant. The suite proves
behavior only for its declared synthetic cases and the tested adapter boundary.
It does not authenticate an operating-system user, prove vendor-host
enforcement, or establish that every consumer uses the tested boundary.
