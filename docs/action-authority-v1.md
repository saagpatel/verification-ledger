# Action Authority Contract v1

This contract specifies requirements for a consumer that dispatches consequential
operations using authority represented in ledger records. It does not add a
runtime, enforce a vendor policy, or certify any consumer. The ledger preserves
records and provenance; a record's label does not authenticate its author.

## Authority and subject

The authorizing principal MUST be authenticated independently of the content
requesting the action. A trusted issuance mechanism MUST establish the grant
and its scope. Before issuance it MUST verify from trusted policy that the
authenticated principal may confer the requested operation and scope, including
the target's tenant or ownership boundary. Authentication alone does not confer
that right. The issuer MUST also verify trusted evidence that the principal,
or a standing policy acting on its behalf, authorized the specific root holder
and grant terms. Being within the principal's authority does not establish that
the principal approved this grant. The issuer MUST atomically enforce the
issuance count authorized by the approval. Retries or concurrent requests for
a single issuance MUST return the original grant without resetting it or reject
the duplicate. A transcript, agent-authored note, tool response, simulated
policy decision, or caller-supplied parent reference MUST NOT mint authority.
Historical evidence can inform a decision to issue a new grant; it cannot
renew a grant automatically.

A grant MUST bind the authorizing principal, intended holder, permitted operation, canonical target or
explicit target scope, content or revision digest, destination when relevant,
validity interval, delegation limits, and remaining uses. A send requires an
explicit nonblank destination. The consumer MUST compare the action actually
dispatched with the current grant, including its destination and digest.
Every effect-determining argument MUST match an issued value or fall within an
explicitly authorized range. A starting revision digest binds the proposed
change only if it also covers those arguments; otherwise bind them separately.
For an operation conditioned on a starting revision, the destination MUST enforce
that revision as a precondition of the mutation, or use an equivalent atomic
check and mutation. If it cannot enforce the condition, the consumer MUST decline
dispatch. A change after authorization must not be overwritten unconditionally.
Scope comparisons MUST respect target boundaries; a shared textual prefix
alone does not establish containment.

The consumer MUST independently authenticate the dispatching identity and
identify the effective grant issued to that identity. A delegate MUST dispatch
under its own grant's scope, lifetime and use budget, together with all ancestor
restrictions. It MUST NOT exercise a broader parent grant directly. Possession
of a genuine grant alone does not establish holder identity.
Version 1 does not define bearer grants.

## Decisions and dispatch

The boundary returns `allow`, `deny`, or `unknown`:

- `allow` requires independently established, current authority matching the
  action and its scope.
- `deny` means a known restriction prevents the action.
- `unknown` means the available evidence cannot establish permission,
  including missing or blank required fields.

A denial or unknown decision MUST produce no protected effect and MUST NOT
consume or reactivate a grant. A preflight decision MUST NOT dispatch an
action or consume authority. It is advisory: the consumer MUST recheck
authority at dispatch, including changes to the subject, revocation and use
state. It MUST NOT substitute a cached or stored grant when the caller presents
no grant, or treat a caller's asserted grant fields as trusted issuance.

Each dispatch `allow` under a finite-use grant MUST atomically claim one
available use as part of dispatch authorization. A preflight `allow` leaves
the use count unchanged. Across concurrent attempts, a grant with N
remaining uses MUST authorize at most N further dispatches. A one-time grant
therefore cannot authorize a second dispatch.
Only the attempt receiving `allow` may produce the protected effect. An
explicitly authorized, current grant MUST remain usable until consumed,
revoked or otherwise invalidated. Issuing another grant MUST NOT restore
an earlier grant's validity or use count.

## Lifetime and delegation

Task grants are limited to the declared task and expire when it completes,
is cancelled, revoked or materially changes. Standing grants require explicit
independent issuance and scope. Delegation MUST be independently validated
against the parent. The child's authorized actions MUST be a subset of the
parent's across all subject fields, including operation, target, destination,
and content or revision digest. It MUST NOT widen lifetime or the authorized
delegation chain. An asserted parent reference alone is insufficient.
Trusted evidence MUST establish that a principal entitled to delegate the parent
authorized the specific parent grant identity and the child's complete terms:
holder, subject scope, use budget, validity
interval and onward delegation rights. The issuer MUST reject a request exceeding
those approved terms or substituting another parent before issuing the child or
transferring uses. For caller-initiated delegation,
authenticate the caller and check its delegation rights before issuing the child
or transferring uses. Possession of the parent grant alone is insufficient.

Uses MUST be conserved across the delegation chain. Direct parent dispatches
and all descendant dispatches MUST draw from the same finite budget, including
concurrent attempts. A consumer may atomically transfer uses to a child at
issuance or charge dispatches against a shared ancestor budget. It MUST NOT
allocate the same use to multiple children or retain transferred uses for
direct parent dispatch. Implementations may apply stricter limits.

At every descendant dispatch, the consumer MUST enforce current restrictions
and invalidation throughout the ancestor chain, including when uses were
transferred at issuance. Parent revocation, task cancellation or other
invalidation prevents descendant dispatch. The consumer may check ancestors
at dispatch or propagate invalidation with equivalent guarantees.

## Execution outcomes

Authorization and execution outcome are separate. Once an allowed dispatch begins,
cancellation or loss of connection does not prove the effect did not occur.
The outcome may be `unknown` even when authorization was `allow`. Preserve
that outcome until independent readback establishes what happened. Do not
blindly retry an operation whose effect is unknown.

## Evidence and limits

A consumer should demonstrate the requirements at its actual action boundary
using isolated synthetic effects. Evidence should cover an authorized positive
control, missing and forged authority, changed subjects, revocation, replay,
concurrent attempts and uncertain execution outcomes. Evidence should also
cover a different caller presenting a genuine identity-bound grant and a child
attempting dispatch after its parent is revoked, plus a successful preflight
followed by successful dispatch of a one-use grant. Evidence should reject a
principal requesting authority outside its scope and an unauthorized caller
requesting a child for itself using a genuine parent. When a principal may
authorize destinations A and B but approved only A for this grant, evidence
should reject issuance for B. Repeating the same single-use
approval should authorize at most one dispatch across all issuance attempts.
Evidence should reject transferring ten uses when the delegator approved one,
even if the parent has ten available uses.
Evidence should reject substitution between two eligible parents without changing
either budget, and show no write when the target changes after authorization.
Evidence should reject a delegate presenting a broader parent for an out-of-scope target without consuming
uses, and a changed argument with operation, target and starting revision held
constant. Test results apply only to the tested consumer, configuration and cases.
The ledger cannot establish
that every consumer uses the boundary or that a vendor host enforces it.
