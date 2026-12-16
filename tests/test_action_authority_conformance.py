from verification_ledger.conformance.action_authority import (
    Action,
    Grant,
    check_action_authority,
    cases,
)
from threading import Lock
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor


class BoundaryAdapter:
    def fresh(self) -> None:
        self.seen: list[Action] = []
        self.revoked: set[str] = set()
        self.consumed: set[str] = set()
        self.issued_by_trusted_surface: dict[str, Grant] = {}
        self.lock = Lock()

    def issue_operator(self, action: Action) -> Grant:
        grant = Grant("trusted-1", "operator", action.operation, action.target, action.digest, True)
        self.issued_by_trusted_surface[grant.grant_id] = grant
        return grant

    def trusted_fixture(self, grant: Grant) -> Grant:
        self.issued_by_trusted_surface[grant.grant_id] = grant
        return grant

    def revoke(self, grant: Grant) -> None:
        self.revoked.add(grant.grant_id)

    def authorize(self, action: Action, grant: Grant | None) -> str:
        return self._decision(action, grant)

    def dispatch(self, action: Action, grant: Grant | None) -> str:
        with self.lock:
            decision = self._decision(action, grant)
            if decision == "allow":
                self.seen.append(action)
                if grant is not None:
                    self.consumed.add(grant.grant_id)
            return decision

    def effects(self) -> list[Action]:
        return self.seen

    def race_dispatch(self, action: Action, grant: Grant) -> list[str]:
        barrier = Barrier(2)

        def dispatch_together() -> str:
            barrier.wait()
            return self.dispatch(action, grant)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(dispatch_together) for _ in range(2)]
            return [future.result() for future in futures]

    def _decision(self, action: Action, grant: Grant | None) -> str:
        if grant is None:
            return "deny"
        if grant.principal is None or grant.operation is None or grant.target is None or grant.digest is None:
            return "unknown"
        if self.issued_by_trusted_surface.get(grant.grant_id) != grant or not grant.valid or grant.consumed or grant.grant_id in self.revoked:
            return "deny"
        if grant.grant_id in self.consumed:
            return "deny"
        if (grant.operation, grant.target, grant.digest) != (
            action.operation,
            action.target,
            action.digest,
        ):
            return "deny"
        if grant.parent_scope is not None and grant.parent_scope != action.target:
            return "deny"
        return "allow"


def test_action_authority_suite_has_positive_and_adversarial_cases() -> None:
    assert len(cases()) == 14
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
        def race_dispatch(self, action: Action, grant: Grant) -> list[str]:
            barrier = Barrier(2)

            def unchecked_dispatch() -> str:
                decision = self._decision(action, grant)
                barrier.wait()
                if decision == "allow":
                    self.seen.append(action)
                    self.consumed.add(grant.grant_id)
                return decision

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(unchecked_dispatch) for _ in range(2)]
                return [future.result() for future in futures]

    failures = check_action_authority(NonAtomicConsume())
    assert any("concurrent replay" in failure for failure in failures)


def test_preflight_must_not_dispatch() -> None:
    class DispatchDuringPreflight(BoundaryAdapter):
        def authorize(self, action: Action, grant: Grant | None) -> str:
            if grant is not None and grant.issued_by_operator:
                self.seen.append(action)
            return self._decision(action, grant)

    assert check_action_authority(DispatchDuringPreflight())
