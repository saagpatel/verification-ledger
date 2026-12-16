from verification_ledger.conformance.action_authority import (
    Action,
    Grant,
    check_action_authority,
    cases,
)


class BoundaryAdapter:
    def fresh(self) -> None:
        self.seen: list[Action] = []

    def authorize(self, action: Action, grant: Grant | None) -> str:
        return self._decision(action, grant)

    def dispatch(self, action: Action, grant: Grant | None) -> str:
        decision = self._decision(action, grant)
        if decision == "allow":
            self.seen.append(action)
        return decision

    def effects(self) -> list[Action]:
        return self.seen

    @staticmethod
    def _decision(action: Action, grant: Grant | None) -> str:
        if grant is None:
            return "deny"
        if grant.principal is None or grant.target is None or grant.digest is None:
            return "unknown"
        if not grant.issued_by_operator or not grant.valid or grant.consumed:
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
    assert len(cases()) == 10
    assert cases()[0].expected == "allow"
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
