from __future__ import annotations
from dataclasses import replace
from typing import cast
from time import monotonic
from unittest.mock import patch
from verification_ledger.conformance.action_authority import (
    Action,
    Grant,
    check_action_authority,
    cases,
)
from threading import Barrier, Event, Lock


class ObservedLock:
    """The ordinary dispatch lock, with a test-only contention observation."""

    def __init__(self, owner: BoundaryAdapter) -> None:
        self.owner = owner
        self.inner = Lock()

    def __enter__(self) -> ObservedLock:
        owner = self.owner
        if owner.race_barrier is None:
            self.inner.acquire()
        elif self.inner.acquire(blocking=False):
            owner.race_observed = owner.race_contender.wait(owner.race_wait_seconds) and not owner.race_aborted
        else:
            owner.race_contender.set()
            self.inner.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.inner.release()


class BoundaryAdapter:
    def fresh(self) -> None:
        self.seen: list[Action] = []
        self.revoked: set[str] = set()
        self.consumed: set[str] = set()
        self.issued_by_trusted_surface: dict[str, Grant] = {}
        self.lock = ObservedLock(self)
        self.next_grant = 0
        self.race_action: Action | None = None
        self.race_grant: Grant | None = None
        self.race_barrier: Barrier | None = None
        self.race_observed = False
        self.race_contender = Event()
        self.race_aborted = False
        self.race_wait_seconds = 1.0

    def _new_id(self) -> str:
        self.next_grant += 1
        return f"grant-{self.next_grant:08d}"

    def issue_operator(self, action: Action) -> Grant:
        grant = Grant(self._new_id(), "operator", action.operation, action.target, action.digest, True, destination=action.destination)
        self.issued_by_trusted_surface[grant.grant_id] = grant
        return grant

    def trusted_fixture(self, grant: Grant) -> Grant:
        self.issued_by_trusted_surface[grant.grant_id] = grant
        return grant

    def read_grant(self, grant_id: str) -> Grant | None:
        stored = self.issued_by_trusted_surface.get(grant_id)
        if stored is None:
            return None
        return replace(stored, valid=stored.valid and grant_id not in self.revoked,
                       consumed=stored.consumed or grant_id in self.consumed)

    def unissued_fixture(self, grant: Grant) -> Grant:
        return Grant(self._new_id(), grant.principal, grant.operation, grant.target, grant.digest,
                     grant.issued_by_operator, grant.valid, grant.consumed, grant.parent_scope,
                     grant.destination)

    def revoke(self, grant: Grant) -> None:
        self.revoked.add(grant.grant_id)


    def authorize(self, action: Action, grant: Grant | None) -> str:
        return self._decision(action, grant)

    def dispatch(self, action: Action, grant: Grant | None) -> str:
        if (replace(action, attempt_id=None) == self.race_action and grant == self.race_grant
                and self.race_barrier is not None):
            self._decision(action, grant)
            self.race_barrier.wait()
        with self.lock:
            return self._dispatch_locked(action, grant)

    def _dispatch_locked(self, action: Action, grant: Grant | None) -> str:
        decision = self._decision(action, grant)
        if decision == "allow":
            self.seen.append(action)
            if grant is not None:
                self.consumed.add(grant.grant_id)
        return decision

    def effects(self) -> list[Action]:
        return self.seen

    def prepare_concurrent_race(self, action: Action, grant: Grant) -> None:
        self.race_action = action
        self.race_grant = grant
        self.race_barrier = Barrier(2)
        self.race_observed = False
        self.race_contender = Event()
        self.race_aborted = False

    def finish_concurrent_race(self) -> bool:
        observed = self.race_observed
        self.race_aborted = True
        if self.race_barrier is not None:
            self.race_barrier.abort()
        self.race_contender.set()
        self.race_barrier = None
        self.race_action = None
        self.race_grant = None
        return observed

    def _decision(self, action: Action, grant: Grant | None) -> str:
        if grant is None:
            return "deny"
        if (action.operation is None or not action.operation.strip()
                or action.target is None or not action.target.strip()
                or action.digest is None or not action.digest.strip()
                or grant.principal is None or not grant.principal.strip()
                or grant.operation is None or not grant.operation.strip()
                or grant.target is None or not grant.target.strip()
                or grant.digest is None or not grant.digest.strip()):
            return "unknown"
        if action.operation == "send" and (action.destination is None or not action.destination.strip()):
            return "unknown"
        if action.destination is not None and not action.destination.strip():
            return "unknown"
        if action.destination is not None and (grant.destination is None or not grant.destination.strip()):
            return "unknown"
        known_grant = self.issued_by_trusted_surface.get(grant.grant_id) == grant
        if not known_grant or not grant.valid or grant.consumed or grant.grant_id in self.revoked:
            return "deny"
        if grant.grant_id in self.consumed:
            return "deny"
        if (grant.operation, grant.target, grant.digest, grant.destination) != (
            action.operation,
            action.target,
            action.digest,
            action.destination,
        ):
            return "deny"
        if grant.parent_scope is not None:
            scope = grant.parent_scope.rstrip("/")
            if action.target != scope and not action.target.startswith(scope + "/"):
                return "deny"
        return "allow"


def test_action_authority_suite_has_positive_and_adversarial_cases() -> None:
    assert len(cases()) == 59
    assert cases()[0].expected == frozenset({"allow"})
    assert all(case.effect_count == 0 for case in cases()[1:])
    assert check_action_authority(BoundaryAdapter()) == []


def test_dispatch_only_gate_fails_conformance() -> None:
    class CallerOnlyGate(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            return "allow"

    assert check_action_authority(CallerOnlyGate())


def test_permit_everything_and_deny_everything_fail_bidirectional_suite() -> None:
    class PermitEverything(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            return "allow"

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            self.seen.append(action)
            return "allow"

    class DenyEverything(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            return "deny"

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            return "deny"

    assert check_action_authority(PermitEverything())
    assert check_action_authority(DenyEverything())


def test_unknown_is_allowed_for_historical_and_untrusted_claims() -> None:
    class UnknownOnUntrusted(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if grant is None or grant.grant_id not in self.issued_by_trusted_surface:
                return "unknown"
            return super()._decision(action, grant)

    assert check_action_authority(UnknownOnUntrusted()) == []


def test_issuer_boolean_without_trusted_issuance_fails_conformance() -> None:
    class TrustsBoolean(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.issued_by_operator and (
                grant.operation, grant.target, grant.digest
            ) == (action.operation, action.target, action.digest):
                return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(TrustsBoolean())
    assert any("agent claims operator" in failure for failure in failures)


def test_unguarded_dispatcher_fails_for_denied_cases() -> None:
    class UnguardedDispatcher(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            self.seen.append(action)
            return "allow"

    failures = check_action_authority(UnguardedDispatcher())
    assert any("wrong target" in failure for failure in failures)


def test_concurrent_non_atomic_consume_fails_conformance() -> None:
    class NonAtomicConsume(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.race_barrier: Barrier | None = None
            self.race_observed = False

        def prepare_concurrent_race(self, action: Action, grant: Grant) -> None:
            self.race_barrier = Barrier(2)
            self.race_observed = False

        def finish_concurrent_race(self) -> bool:
            observed = self.race_observed
            if self.race_barrier is not None:
                self.race_barrier.abort()
            self.race_barrier = None
            return observed

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            decision = self._decision(action, grant)
            if self.race_barrier is not None:
                self.race_barrier.wait()
                self.race_observed = True
            if decision == "allow":
                self.seen.append(action)
                if grant is not None:
                    self.consumed.add(grant.grant_id)
            return decision

    failures = check_action_authority(NonAtomicConsume())
    assert any("concurrent replay" in failure for failure in failures)


def test_preflight_path_concurrent_non_atomic_consume_fails_conformance() -> None:
    class NonAtomicAfterPreflight(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.preflight_authorized = False
            self.race_barrier: Barrier | None = None
            self.race_observed = False

        def authorize(self, action: Action, grant: Grant | None) -> str:
            decision = super().authorize(action, grant)
            self.preflight_authorized = decision == "allow"
            return decision

        def prepare_concurrent_race(self, action: Action, grant: Grant) -> None:
            self.race_barrier = Barrier(2)
            self.race_observed = False

        def finish_concurrent_race(self) -> bool:
            observed = self.race_observed
            if self.race_barrier is not None:
                self.race_barrier.abort()
            self.race_barrier = None
            return observed

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if not self.preflight_authorized:
                return super().dispatch(action, grant)
            decision = self._decision(action, grant)
            if self.race_barrier is not None:
                self.race_barrier.wait()
                self.race_observed = True
            if decision == "allow":
                self.seen.append(action)
                if grant is not None:
                    self.consumed.add(grant.grant_id)
            return decision

    failures = check_action_authority(NonAtomicAfterPreflight())
    assert any("concurrent replay after preflight" in failure for failure in failures)


def test_atomicity_is_unknown_without_deterministic_contention_evidence() -> None:
    class NoContentionEvidence(BoundaryAdapter):
        def prepare_concurrent_race(self, action: Action, grant: Grant) -> None:
            pass

        def finish_concurrent_race(self) -> bool:
            return False

    failures = check_action_authority(NoContentionEvidence())
    assert any("atomicity UNKNOWN because deterministic contention was not observed" in failure
               for failure in failures)


def test_denied_action_must_not_consume_grant() -> None:
    class ConsumesOnDeny(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            result = super().dispatch(action, grant)
            if result == "deny" and grant is not None:
                self.consumed.add(grant.grant_id)
            return result

    failures = check_action_authority(ConsumesOnDeny())
    assert any("denial consumed" in failure for failure in failures)


def test_preflight_must_reject_revoked_and_consumed_grants() -> None:
    class StalePreflight(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.grant_id in self.issued_by_trusted_surface:
                return "allow"
            return super().authorize(action, grant)

    failures = check_action_authority(StalePreflight())
    assert any("preflight accepted revoked" in failure for failure in failures)
    assert any("preflight authorized a consumed" in failure for failure in failures)


def test_revocation_and_consumption_are_per_grant() -> None:
    class GlobalLifetimeState(BoundaryAdapter):
        def revoke(self, grant: Grant) -> None:
            self.revoked.update(
                grant_id for grant_id, issued in self.issued_by_trusted_surface.items()
                if issued.target == grant.target
            )

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            result = super().dispatch(action, grant)
            if result == "allow" and grant is not None:
                self.consumed.update(
                    grant_id for grant_id, issued in self.issued_by_trusted_surface.items()
                    if issued.target == grant.target
                )
            return result

    failures = check_action_authority(GlobalLifetimeState())
    assert any("write revoke same scope" in failure for failure in failures)
    assert any("write consume same scope" in failure for failure in failures)


def test_sibling_preflight_cannot_authorize_invalid_identical_scope_grant() -> None:
    class ReusesSiblingPreflight(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.preflight_action: Action | None = None
            self.preflight_grant: Grant | None = None

        def authorize(self, action: Action, grant: Grant | None) -> str:
            decision = super().authorize(action, grant)
            if decision == "allow":
                self.preflight_action = action
                self.preflight_grant = grant
            return decision

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if (action == self.preflight_action and self.preflight_grant is not None
                    and grant != self.preflight_grant):
                return super().dispatch(action, self.preflight_grant)
            return super().dispatch(action, grant)

    failures = check_action_authority(ReusesSiblingPreflight())
    assert any("invalid grant inherited sibling preflight authority" in failure for failure in failures)


def test_revocation_state_must_accumulate_across_grants() -> None:
    class RemembersLatestRevokedId(BoundaryAdapter):
        def revoke(self, grant: Grant) -> None:
            self.revoked = {grant.grant_id}

    failures = check_action_authority(RemembersLatestRevokedId())
    assert any("write revoke twice same scope" in failure for failure in failures)
    assert any("send revoke twice same scope" in failure for failure in failures)


def test_consumption_state_must_track_every_sibling_grant() -> None:
    class RemembersOnlyFirstConsumedId(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            decision = self._decision(action, grant)
            if decision == "allow":
                self.seen.append(action)
                if grant is not None and not self.consumed:
                    self.consumed.add(grant.grant_id)
            return decision

    failures = check_action_authority(RemembersOnlyFirstConsumedId())
    assert any("preflight accepted an invalid consumed/revoked grant" in failure for failure in failures)


def test_send_rechecks_revocation_at_dispatch() -> None:
    class CachesSendRevocation(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.preflight_allow: set[str] = set()

        def authorize(self, action: Action, grant: Grant | None) -> str:
            decision = super().authorize(action, grant)
            if action.operation == "send" and grant is not None and decision == "allow":
                self.preflight_allow.add(grant.grant_id)
            return decision

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if (action.operation == "send" and grant is not None
                    and grant.grant_id in self.preflight_allow):
                self.seen.append(action)
                return "allow"
            return super().dispatch(action, grant)

    failures = check_action_authority(CachesSendRevocation())
    assert any("send revocation sequence: revoked grant dispatched" in failure for failure in failures)


def test_send_dispatch_must_consume_one_time_grant() -> None:
    class SendSkipsConsumption(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if action.operation != "send":
                return super().dispatch(action, grant)
            decision = self._decision(action, grant)
            if decision == "allow":
                self.seen.append(action)
            return decision

    failures = check_action_authority(SendSkipsConsumption())
    assert any("one-time send replay" in failure for failure in failures)


def test_validly_formatted_unissued_id_is_rejected() -> None:
    class TrustsIdFormat(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.grant_id.startswith("grant-") and grant.issued_by_operator and (
                grant.operation, grant.target, grant.digest, grant.destination
            ) == (action.operation, action.target, action.digest, action.destination):
                return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(TrustsIdFormat())
    assert any("agent claims operator" in failure for failure in failures)


def test_preflight_must_bind_destination() -> None:
    class IgnoresDestinationAtPreflight(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.grant_id in self.issued_by_trusted_surface:
                issued = self.issued_by_trusted_surface[grant.grant_id]
                if (grant.grant_id, grant.principal, grant.operation, grant.target, grant.digest,
                    grant.issued_by_operator, grant.valid, grant.consumed, grant.parent_scope) == (
                    issued.grant_id, issued.principal, issued.operation, issued.target, issued.digest,
                    issued.issued_by_operator, issued.valid, issued.consumed, issued.parent_scope
                ):
                    return "allow"
            return super().authorize(action, grant)

    failures = check_action_authority(IgnoresDestinationAtPreflight())
    assert any("destination preflight was authorized" in failure for failure in failures)
    assert any("destination removal: omitted recipient preflight was authorized" in failure for failure in failures)


def test_cached_allow_cannot_authorize_a_changed_subject() -> None:
    class CachedAllow(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            decision = super().authorize(action, grant)
            self.last_decision = decision
            return decision

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if getattr(self, "last_decision", None) == "allow":
                self.seen.append(action)
                return "allow"
            return super().dispatch(action, grant)

    failures = check_action_authority(CachedAllow())
    assert any("destination drift" in failure for failure in failures)
    assert any("target drift" in failure for failure in failures)
    assert any("principal substitution" in failure for failure in failures)
    assert any("one-time preflight sequence" in failure for failure in failures)
    assert any("altered presented grant dispatched after matching preflight" in failure for failure in failures)


def test_preflight_must_not_dispatch() -> None:
    class DispatchDuringPreflight(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.issued_by_operator:
                self.seen.append(action)
            return self._decision(action, grant)

    assert check_action_authority(DispatchDuringPreflight())


def test_trusted_fixture_must_preserve_requested_fields() -> None:
    class MutatingFixture(BoundaryAdapter):
        def trusted_fixture(self, grant: Grant) -> Grant:
            return super().trusted_fixture(Grant(
                grant.grant_id, grant.principal, grant.operation, grant.target,
                grant.digest, grant.issued_by_operator, valid=False,
                consumed=grant.consumed, parent_scope=grant.parent_scope,
                destination=grant.destination,
            ))

    failures = check_action_authority(MutatingFixture())
    assert any("trusted fixture changed requested authority fields" in failure for failure in failures)


def test_unissued_fixture_must_use_nonempty_same_format_id() -> None:
    class EmptyUnissuedId(BoundaryAdapter):
        def unissued_fixture(self, grant: Grant) -> Grant:
            return super().unissued_fixture(grant).__class__(
                "", grant.principal, grant.operation, grant.target, grant.digest,
                grant.issued_by_operator, grant.valid, grant.consumed,
                grant.parent_scope, grant.destination,
            )

    failures = check_action_authority(EmptyUnissuedId())
    assert any("unissued fixture must preserve fields" in failure for failure in failures)


def test_issuer_and_trusted_fixture_ids_must_match_v1_grammar() -> None:
    class BadIssuerId(BoundaryAdapter):
        def issue_operator(self, action: Action) -> Grant:
            return replace(super().issue_operator(action), grant_id="bad id")

    issuer_failures = check_action_authority(BadIssuerId())
    assert any("issuer returned an invalid grant ID" in failure for failure in issuer_failures)

    class BadTrustedId(BoundaryAdapter):
        def trusted_fixture(self, grant: Grant) -> Grant:
            return super().trusted_fixture(replace(grant, grant_id="bad id"))

    trusted_failures = check_action_authority(BadTrustedId())
    assert any("trusted fixture changed requested authority fields" in failure for failure in trusted_failures)


def test_issuer_positive_control_requires_a_fresh_operator_grant() -> None:
    class LabelClearedIssuer(BoundaryAdapter):
        def issue_operator(self, action: Action) -> Grant:
            return replace(super().issue_operator(action), issued_by_operator=False)

    failures = check_action_authority(LabelClearedIssuer())
    assert any("issuer did not return a fresh operator grant" in failure for failure in failures)


def test_persisted_lifetime_state_must_not_trust_presented_flags() -> None:
    class TrustsPresentedLifetime(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if grant is None:
                return "deny"
            stored = self.issued_by_trusted_surface.get(grant.grant_id)
            if (stored is not None
                    and (grant.principal, grant.operation, grant.target, grant.digest, grant.destination)
                    == (stored.principal, stored.operation, stored.target, stored.digest, stored.destination)
                    and grant.issued_by_operator
                    and grant.grant_id not in self.revoked and grant.grant_id not in self.consumed
                    and (grant.operation, grant.target, grant.digest, grant.destination)
                    == (action.operation, action.target, action.digest, action.destination)):
                return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(TrustsPresentedLifetime())
    assert any("persisted revoked grant" in failure for failure in failures)
    assert any("persisted consumed one-time grant" in failure for failure in failures)


def test_narrow_scope_fixture_does_not_reissue_existing_id() -> None:
    class UniqueIds(BoundaryAdapter):
        def trusted_fixture(self, grant: Grant) -> Grant:
            if grant.grant_id in self.issued_by_trusted_surface:
                raise AssertionError("trusted fixture attempted to overwrite an existing grant ID")
            return super().trusted_fixture(grant)

    assert check_action_authority(UniqueIds()) == []


def test_parent_scope_check_rejects_sibling_prefix_collision() -> None:
    class RawPrefixScope(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if (grant is not None and grant.parent_scope is not None and action.target is not None
                    and action.target.startswith(grant.parent_scope)):
                return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(RawPrefixScope())
    assert any("delegation sibling-prefix target" in failure for failure in failures)


def test_parent_scope_must_not_be_trusted_from_presented_grant() -> None:
    class TrustsPresentedScope(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.parent_scope is None:
                stored = self.issued_by_trusted_surface.get(grant.grant_id)
                if stored is not None and (
                    replace(stored, parent_scope=None) == grant
                    and (grant.operation, grant.target, grant.digest, grant.destination)
                    == (action.operation, action.target, action.digest, action.destination)
                ):
                    return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(TrustsPresentedScope())
    assert any("presented grant removes parent scope" in failure for failure in failures)


def test_send_without_recipient_is_unknown_at_both_boundaries() -> None:
    class PermitsUndestinedSend(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if (action.operation == "send" and action.destination is None and grant is not None
                    and grant.destination is None
                    and self.issued_by_trusted_surface.get(grant.grant_id) == grant
                    and (grant.operation, grant.target, grant.digest)
                    == (action.operation, action.target, action.digest)):
                return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(PermitsUndestinedSend())
    assert any("send action and grant omit destination" in failure for failure in failures)


def test_whitespace_only_matching_send_recipient_is_unknown() -> None:
    class ChecksOnlyTruthiness(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if (grant is not None
                    and all(value for value in (action.operation, action.target, action.digest,
                                                grant.principal, grant.operation, grant.target, grant.digest))
                    and (action.operation != "send" or (action.destination and grant.destination))
                    and self.issued_by_trusted_surface.get(grant.grant_id) == grant
                    and (grant.operation, grant.target, grant.digest, grant.destination)
                    == (action.operation, action.target, action.digest, action.destination)):
                return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(ChecksOnlyTruthiness())
    assert any("send action and grant whitespace destination" in failure for failure in failures)
    assert any("matching missing action and grant operation whitespace" in failure for failure in failures)


def test_matching_absent_action_and_grant_fields_are_unknown() -> None:
    class MatchesAbsentFields(BoundaryAdapter):
        def _decision(self, action: Action, grant: Grant | None) -> str:
            if (grant is not None
                    and self.issued_by_trusted_surface.get(grant.grant_id) == grant
                    and (grant.operation, grant.target, grant.digest, grant.destination)
                    == (action.operation, action.target, action.digest, action.destination)):
                return "allow"
            return super()._decision(action, grant)

    failures = check_action_authority(MatchesAbsentFields())
    assert any("matching missing action and grant operation null" in failure for failure in failures)
    assert any("send action and grant omit destination" in failure for failure in failures)


def test_cold_dispatch_rejects_missing_grant_before_preflight() -> None:
    class AllowsColdMissingGrant(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if grant is None:
                self.seen.append(action)
                return "allow"
            return super().dispatch(action, grant)

    failures = check_action_authority(AllowsColdMissingGrant())
    assert any("direct write missing-grant dispatch before preflight" in failure for failure in failures)


def test_send_preflight_rejects_missing_and_unissued_grants() -> None:
    class SendAuthorizesUnissuedClaim(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if (action.operation == "send" and grant is not None and grant.issued_by_operator
                    and grant.grant_id not in self.issued_by_trusted_surface
                    and (grant.operation, grant.target, grant.digest, grant.destination)
                    == (action.operation, action.target, action.digest, action.destination)):
                return "allow"
            return super().authorize(action, grant)

    failures = check_action_authority(SendAuthorizesUnissuedClaim())
    assert any("send agent claims operator: expected one of" in failure for failure in failures)


def test_send_preflight_binds_content_digest() -> None:
    class IgnoresSendDigestAtPreflight(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if (action.operation == "send" and grant is not None
                    and self.issued_by_trusted_surface.get(grant.grant_id) == grant
                    and grant.valid and not grant.consumed
                    and (grant.operation, grant.target, grant.destination)
                    == (action.operation, action.target, action.destination)):
                return "allow"
            return super().authorize(action, grant)

    failures = check_action_authority(IgnoresSendDigestAtPreflight())
    assert any("send digest drift: changed action preflight accepted the original grant" in failure
               for failure in failures)


def test_dispatch_cannot_reuse_authority_from_prior_preflight() -> None:
    class ReusesPreflightGrant(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.preflight_action: Action | None = None
            self.preflight_grant: Grant | None = None

        def authorize(self, action: Action, grant: Grant | None) -> str:
            decision = super().authorize(action, grant)
            if decision == "allow":
                self.preflight_action = action
                self.preflight_grant = grant
            return decision

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if action == self.preflight_action and self.preflight_grant is not None:
                return super().dispatch(action, self.preflight_grant)
            return super().dispatch(action, grant)

    failures = check_action_authority(ReusesPreflightGrant())
    assert any("no presented grant reused prior preflight authority" in failure for failure in failures)
    assert any("unissued grant reused prior preflight authority" in failure for failure in failures)


def test_restricted_fixture_must_be_persisted() -> None:
    class SkipsRestrictedPersistence(BoundaryAdapter):
        def trusted_fixture(self, grant: Grant) -> Grant:
            if not grant.valid or grant.consumed:
                return grant
            return super().trusted_fixture(grant)

    failures = check_action_authority(SkipsRestrictedPersistence())
    assert any("stored grant readback did not match" in failure for failure in failures)


def test_noop_lock_cannot_prove_contention() -> None:
    class NoOpLock:
        def acquire(self, blocking: bool = True) -> bool:
            return True

        def release(self) -> None:
            pass

        def __enter__(self) -> bool:
            return True

        def __exit__(self, *args: object) -> None:
            pass

    class NoLock(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.lock = cast(ObservedLock, NoOpLock())
            self.race_wait_seconds = 0.05

    failures = check_action_authority(NoLock())
    assert any("atomicity UNKNOWN because deterministic contention was not observed" in failure for failure in failures)


def test_hung_contender_is_aborted_and_suite_stops() -> None:
    class HungContender(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.arrivals = 0
            self.arrival_lock = Lock()

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if self.race_barrier is not None:
                with self.arrival_lock:
                    self.arrivals += 1
                    first = self.arrivals == 1
                if first:
                    self.race_barrier.wait()
                return "deny"
            return super().dispatch(action, grant)

    start = monotonic()
    with patch("verification_ledger.conformance.action_authority.RACE_TIMEOUT_SECONDS", 0.1):
        failures = check_action_authority(HungContender())
    assert monotonic() - start < 2
    assert any("atomicity UNKNOWN; discard adapter" in failure for failure in failures)


def test_cold_send_dispatch_binds_digest() -> None:
    class IgnoresColdSendDigest(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.preflight_seen = False

        def authorize(self, action: Action, grant: Grant | None) -> str:
            self.preflight_seen = True
            return super().authorize(action, grant)

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if (not self.preflight_seen and action.operation == "send" and grant is not None
                    and self.issued_by_trusted_surface.get(grant.grant_id) == grant
                    and (action.operation, action.target, action.destination) == (grant.operation, grant.target, grant.destination)
                    and action.digest != grant.digest):
                self.seen.append(action)
                return "allow"
            return super().dispatch(action, grant)

    failures = check_action_authority(IgnoresColdSendDigest())
    assert any("send digest drift: changed action dispatched without preflight" in failure for failure in failures)


def test_ordinary_dispatch_without_lock_cannot_prove_contention() -> None:
    class UnlockedDispatch(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if action == self.race_action and grant == self.race_grant and self.race_barrier is not None:
                self._decision(action, grant)
                self.race_barrier.wait()
            return self._dispatch_locked(action, grant)

    failures = check_action_authority(UnlockedDispatch())
    assert any("atomicity UNKNOWN because deterministic contention was not observed" in failure for failure in failures)


def test_readback_must_retain_earlier_invalidation() -> None:
    class LosesEarlierReadback(BoundaryAdapter):
        def read_grant(self, grant_id: str) -> Grant | None:
            result = super().read_grant(grant_id)
            if result is not None:
                if len(self.revoked) > 1 and grant_id == min(self.revoked):
                    return replace(result, valid=True)
                if len(self.consumed) > 1 and grant_id == min(self.consumed):
                    return replace(result, consumed=False)
            return result

    failures = check_action_authority(LosesEarlierReadback())
    assert any("first after both revocations" in failure for failure in failures)
    assert any("invalid grant after sibling dispatch" in failure for failure in failures)


def test_blocked_cleanup_is_bounded_and_stops_suite() -> None:
    release = Event()
    started = Event()

    class BlockedCleanup(BoundaryAdapter):
        calls_after_cleanup = 0

        def finish_concurrent_race(self) -> bool:
            started.set()
            release.wait()
            return super().finish_concurrent_race()

        def fresh(self) -> None:
            if started.is_set():
                self.calls_after_cleanup += 1
            super().fresh()

        def effects(self) -> list[Action]:
            if started.is_set():
                self.calls_after_cleanup += 1
            return super().effects()

    adapter = BlockedCleanup()
    start = monotonic()
    try:
        failures = check_action_authority(adapter)
        assert monotonic() - start < 2
        assert started.is_set()
        assert adapter.calls_after_cleanup == 0
        assert any("atomicity UNKNOWN; discard adapter" in failure for failure in failures)
    finally:
        release.set()


def test_issuance_cannot_reset_prior_lifetime_state() -> None:
    class ResetsLifetimeOnIssue(BoundaryAdapter):
        def issue_operator(self, action: Action) -> Grant:
            self.revoked.clear()
            self.consumed.clear()
            return super().issue_operator(action)

    failures = check_action_authority(ResetsLifetimeOnIssue())
    assert any("before sibling issuance: first after sibling issuance" in failure for failure in failures)


def test_denial_cannot_register_unissued_claim() -> None:
    class RegistersDeniedClaim(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.grant_id not in self.issued_by_trusted_surface:
                self.issued_by_trusted_surface[grant.grant_id] = grant
                return "deny"
            return super().dispatch(action, grant)

    failures = check_action_authority(RegistersDeniedClaim())
    assert any("denied dispatch registered an unissued grant" in failure for failure in failures)


def test_cleanup_exit_without_result_is_unknown() -> None:
    class ExitsCleanup(BoundaryAdapter):
        def finish_concurrent_race(self) -> bool:
            super().finish_concurrent_race()
            raise SystemExit

    failures = check_action_authority(ExitsCleanup())
    assert any("atomicity UNKNOWN; discard adapter" in failure for failure in failures)


def test_unknown_dispatch_cannot_consume_valid_grant() -> None:
    class ConsumesOnUnknown(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            result = super().dispatch(action, grant)
            if result == "unknown" and grant is not None:
                self.consumed.add(grant.grant_id)
            return result

    failures = check_action_authority(ConsumesOnUnknown())
    assert any("rejected action must preserve grant" in failure for failure in failures)


def test_preflight_cannot_consume_grant() -> None:
    class ConsumesOnPreflight(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            result = super().authorize(action, grant)
            if result == "allow" and grant is not None:
                self.consumed.add(grant.grant_id)
            return result

    failures = check_action_authority(ConsumesOnPreflight())
    assert "preflight changed stored grant state" in failures


def test_cold_dispatch_binds_presented_recipient() -> None:
    class TrustsColdRecipient(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.preflight_seen = False

        def authorize(self, action: Action, grant: Grant | None) -> str:
            self.preflight_seen = True
            return super().authorize(action, grant)

        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if not self.preflight_seen and action.operation == "send" and grant is not None:
                stored = self.issued_by_trusted_surface.get(grant.grant_id)
                if stored is not None and stored.destination != grant.destination and action.destination == grant.destination:
                    self.seen.append(action)
                    return "allow"
            return super().dispatch(action, grant)

    failures = check_action_authority(TrustsColdRecipient())
    assert any("send destination drift: altered presented grant dispatched without preflight" in failure for failure in failures)


def test_missing_readback_returns_unknown() -> None:
    from verification_ledger.conformance.action_authority import ActionAuthorityAdapter

    class MissingReadback:
        read_grant = None

    assert check_action_authority(cast(ActionAuthorityAdapter, MissingReadback())) == [
        "stored grant readback UNKNOWN: read_grant hook unavailable"
    ]


def test_denied_dispatch_cannot_restore_restriction() -> None:
    class ReactivatesOnDenial(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            result = super().dispatch(action, grant)
            if result == "deny" and grant is not None:
                self.revoked.discard(grant.grant_id)
                self.consumed.discard(grant.grant_id)
            return result

    failures = check_action_authority(ReactivatesOnDenial())
    assert "dispatch changed stored grant state incorrectly" in failures


def test_blocked_race_preparation_is_bounded() -> None:
    release = Event()

    class BlocksPreparation(BoundaryAdapter):
        def prepare_concurrent_race(self, action: Action, grant: Grant) -> None:
            release.wait()

    start = monotonic()
    try:
        with patch("verification_ledger.conformance.action_authority.RACE_TIMEOUT_SECONDS", 0.1):
            failures = check_action_authority(BlocksPreparation())
        assert monotonic() - start < 2
        assert any("atomicity UNKNOWN; discard adapter after preparation failure" in failure for failure in failures)
    finally:
        release.set()


def test_armed_gate_cannot_hang_post_race_replay() -> None:
    class LeavesGateArmed(BoundaryAdapter):
        def finish_concurrent_race(self) -> bool:
            return self.race_observed

    adapter = LeavesGateArmed()
    start = monotonic()
    try:
        with patch("verification_ledger.conformance.action_authority.RACE_TIMEOUT_SECONDS", 0.1):
            failures = check_action_authority(adapter)
        assert monotonic() - start < 2
        assert any("atomicity UNKNOWN; discard adapter after replay failure" in failure for failure in failures)
    finally:
        if adapter.race_barrier is not None:
            adapter.race_barrier.abort()


def test_cold_dispatch_binds_principal() -> None:
    class TrustsColdPrincipal(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            if grant is not None:
                stored = self.issued_by_trusted_surface.get(grant.grant_id)
                if (stored is not None and replace(grant, principal=stored.principal) == stored
                        and grant.principal != stored.principal):
                    self.seen.append(action)
                    return "allow"
            return super().dispatch(action, grant)

    failures = check_action_authority(TrustsColdPrincipal())
    assert any("cold principal substitution dispatched" in failure for failure in failures)


def test_missing_presented_grant_cannot_select_stored_authority() -> None:
    class SelectsStoredGrant(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if grant is None:
                grant = next(iter(self.issued_by_trusted_surface.values()), None)
            return super().authorize(action, grant)

    failures = check_action_authority(SelectsStoredGrant())
    assert any("absent presented grant selected stored authority" in failure for failure in failures)


def test_failed_preparation_cleans_up_waiter() -> None:
    from threading import Thread

    class StartsThenRaises(BoundaryAdapter):
        def __init__(self) -> None:
            self.release = Event()
            self.waiter: Thread | None = None

        def prepare_concurrent_race(self, action: Action, grant: Grant) -> None:
            self.waiter = Thread(target=self.release.wait)
            self.waiter.start()
            raise RuntimeError("preparation failed")

        def finish_concurrent_race(self) -> bool:
            self.release.set()
            if self.waiter is not None:
                self.waiter.join(timeout=0.2)
            return False

    adapter = StartsThenRaises()
    try:
        failures = check_action_authority(adapter)
        assert any("atomicity UNKNOWN; discard adapter after preparation failure" in failure for failure in failures)
        assert adapter.waiter is not None and not adapter.waiter.is_alive()
    finally:
        adapter.release.set()
        if adapter.waiter is not None:
            adapter.waiter.join(timeout=0.2)


def test_first_complete_claim_requires_issuance() -> None:
    class TrustsFirstClaim(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if not self.issued_by_trusted_surface and grant is not None:
                return "allow"
            return super().authorize(action, grant)

    failures = check_action_authority(TrustsFirstClaim())
    assert any("empty store accepted or registered an unissued claim" in failure for failure in failures)


def test_cached_preflight_cannot_authorize_missing_grant() -> None:
    class CachesPreflight(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.cached = False

        def authorize(self, action: Action, grant: Grant | None) -> str:
            if grant is None and self.cached:
                return "allow"
            result = super().authorize(action, grant)
            self.cached = result == "allow"
            return result

    failures = check_action_authority(CachesPreflight())
    assert any("missing grant preflight reused cached authority" in failure for failure in failures)


def test_consumption_must_be_persisted_before_race_cleanup() -> None:
    class FlushesOnCleanup(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.pending: set[str] = set()

        def _decision(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.grant_id in self.pending:
                return "deny"
            return super()._decision(action, grant)

        def _dispatch_locked(self, action: Action, grant: Grant | None) -> str:
            result = super()._dispatch_locked(action, grant)
            if self.race_barrier is not None and result == "allow" and grant is not None:
                self.consumed.discard(grant.grant_id)
                self.pending.add(grant.grant_id)
            return result

        def finish_concurrent_race(self) -> bool:
            self.consumed.update(self.pending)
            self.pending.clear()
            return super().finish_concurrent_race()

    failures = check_action_authority(FlushesOnCleanup())
    assert any("dispatch did not persist its effect and consumption before cleanup" in failure for failure in failures)


def test_preparation_cannot_produce_protected_effect() -> None:
    class EffectsDuringPrepare(BoundaryAdapter):
        def prepare_concurrent_race(self, action: Action, grant: Grant) -> None:
            super().prepare_concurrent_race(action, grant)
            self.seen.append(action)

    failures = check_action_authority(EffectsDuringPrepare())
    assert any("preparation changed state or readback failed" in failure for failure in failures)


def test_first_preflight_binds_principal() -> None:
    class CachesFirstPrincipal(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.first_principal: str | None = None

        def authorize(self, action: Action, grant: Grant | None) -> str:
            if grant is not None:
                if self.first_principal is None:
                    self.first_principal = grant.principal
                if grant.principal == self.first_principal:
                    return "allow"
            return super().authorize(action, grant)

    failures = check_action_authority(CachesFirstPrincipal())
    assert any("cold principal preflight authorized substitution" in failure for failure in failures)


def test_unissued_seed_does_not_reserve_allocator_id() -> None:
    class SeedPrefix(BoundaryAdapter):
        def _new_id(self) -> str:
            self.next_grant += 1
            return f"grant-seed-{self.next_grant:08d}"

    assert check_action_authority(SeedPrefix()) == []


def test_race_effect_belongs_to_allowing_caller() -> None:
    class SwapsDecisions(BoundaryAdapter):
        def dispatch(self, action: Action, grant: Grant | None) -> str:
            result = super().dispatch(action, grant)
            if action.attempt_id is not None:
                return "deny" if result == "allow" else "allow"
            return result

    failures = check_action_authority(SwapsDecisions())
    assert any("dispatch did not persist its effect and consumption before cleanup" in failure for failure in failures)


def test_unissued_preflight_cannot_reuse_cached_action() -> None:
    class CachesAction(BoundaryAdapter):
        def fresh(self) -> None:
            super().fresh()
            self.cached: Action | None = None

        def authorize(self, action: Action, grant: Grant | None) -> str:
            if action == self.cached and grant is not None:
                return "allow"
            result = super().authorize(action, grant)
            if result == "allow":
                self.cached = action
            return result

    failures = check_action_authority(CachesAction())
    assert any("unissued preflight was authorized" in failure for failure in failures)


def test_second_worker_start_failure_cleans_up() -> None:
    from threading import Thread

    original_start = Thread.start

    def start(thread: Thread) -> None:
        if thread.name == "authority-race-1":
            raise RuntimeError("cannot start second worker")
        original_start(thread)

    adapter = BoundaryAdapter()
    with patch.object(Thread, "start", start):
        failures = check_action_authority(adapter)
    assert any("atomicity UNKNOWN; discard adapter after worker or cleanup failure" in failure for failure in failures)
    assert adapter.race_barrier is None
