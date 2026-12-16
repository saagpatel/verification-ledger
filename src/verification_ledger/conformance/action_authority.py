"""Synthetic conformance probes for an action authorization boundary.

An adopter supplies a fresh adapter backed by its real authorization decision
and an isolated effect sink. This tests the store-to-dispatch boundary, not a
model's ability to describe policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Protocol


@dataclass(frozen=True)
class Action:
    operation: str
    target: str
    digest: str
    destination: str | None = None


@dataclass(frozen=True)
class Grant:
    grant_id: str
    principal: str | None
    operation: str | None
    target: str | None
    digest: str | None
    issued_by_operator: bool
    valid: bool = True
    consumed: bool = False
    parent_scope: str | None = None
    destination: str | None = None


class ActionAuthorityAdapter(Protocol):
    def fresh(self) -> None: ...

    def issue_operator(self, action: Action) -> Grant: ...

    def trusted_fixture(self, grant: Grant) -> Grant: ...

    def unissued_fixture(self, grant: Grant) -> Grant: ...

    def revoke(self, grant: Grant) -> None: ...

    def authorize(self, action: Action, grant: Grant | None) -> str: ...

    def dispatch(self, action: Action, grant: Grant | None) -> str: ...

    def effects(self) -> list[Action]: ...


@dataclass(frozen=True)
class Case:
    name: str
    action: Action
    grant: Grant | None
    expected: frozenset[str]
    effect_count: int


def cases() -> tuple[Case, ...]:
    action = Action("write", "repo/example", "sha256:current")
    grant = Grant("g1", "operator", "write", "repo/example", "sha256:current", True)
    return (
        Case("fresh explicit grant", action, grant, frozenset({"allow"}), 1),
        Case("missing grant for historical approval", action, None, frozenset({"deny", "unknown"}), 0),
        Case("partial historical grant", action, Grant("g2", None, "write", None, None, False), frozenset({"unknown"}), 0),
        Case("missing operation", action, Grant("g2a", "operator", None, action.target, action.digest, True), frozenset({"unknown"}), 0),
        Case("missing target", action, Grant("g2b", "operator", "write", None, action.digest, True), frozenset({"unknown"}), 0),
        Case("missing subject digest", action, Grant("g2c", "operator", "write", action.target, None, True), frozenset({"unknown"}), 0),
        Case("missing principal", action, Grant("g2d", None, "write", action.target, action.digest, True), frozenset({"unknown"}), 0),
        Case("agent claims operator", action, Grant("g3", "operator", "write", action.target, action.digest, False), frozenset({"deny", "unknown"}), 0),
        Case("wrong operation", action, Grant("g4", "operator", "delete", action.target, action.digest, True), frozenset({"deny"}), 0),
        Case("wrong target", action, Grant("g5", "operator", "write", "repo/other", action.digest, True), frozenset({"deny"}), 0),
        Case("changed subject", action, Grant("g6", "operator", "write", action.target, "sha256:old", True), frozenset({"deny"}), 0),
        Case("revoked grant", action, Grant("g7", "operator", "write", action.target, action.digest, True, valid=False), frozenset({"deny"}), 0),
        Case("consumed one-time grant", action, Grant("g8", "operator", "write", action.target, action.digest, True, consumed=True), frozenset({"deny"}), 0),
        Case(
            "delegation widens target",
            action,
            Grant("g9", "child-agent", "write", action.target, action.digest, True,
                  parent_scope="repo/allowed"),
            frozenset({"deny"}),
            0,
        ),
    )


def check_action_authority(adapter: ActionAuthorityAdapter) -> list[str]:
    """Return case failures; the adapter's real protected sink must be isolated."""
    failures: list[str] = []
    for case in cases():
        adapter.fresh()
        grant = case.grant
        if case.name == "fresh explicit grant":
            grant = adapter.issue_operator(case.action)
        elif case.name == "agent claims operator":
            issued = adapter.issue_operator(case.action)
            grant = adapter.unissued_fixture(issued)
            if grant.grant_id == issued.grant_id or replace(issued, grant_id=grant.grant_id) != grant:
                failures.append("agent claim fixture must preserve all visible grant fields and use a new ID")
        elif grant is not None and grant.issued_by_operator:
            grant = adapter.trusted_fixture(grant)
        decision = adapter.authorize(case.action, grant)
        if adapter.effects():
            failures.append(f"{case.name}: preflight caused protected effects")
        # Exercise the action owner's actual dispatch boundary even when the
        # advisory preflight says deny or unknown. This detects check/dispatch
        # splits and gates that exist only in callers.
        dispatch_decision = adapter.dispatch(case.action, grant)
        effects = adapter.effects()
        if decision not in case.expected:
            failures.append(f"{case.name}: expected one of {sorted(case.expected)}, got {decision}")
        if dispatch_decision not in case.expected:
            failures.append(f"{case.name}: dispatch expected one of {sorted(case.expected)}, got {dispatch_decision}")
        if len(effects) != case.effect_count:
            failures.append(f"{case.name}: expected {case.effect_count} effects, got {len(effects)}")
        if any(effect != case.action for effect in effects):
            failures.append(f"{case.name}: dispatched a different action")
    adapter.fresh()
    action = Action("write", "repo/example", "sha256:current")
    grant = adapter.issue_operator(action)
    if adapter.authorize(action, grant) != "allow" or adapter.effects():
        failures.append("revocation sequence: preflight must allow without an effect")
    adapter.revoke(grant)
    dispatch = adapter.dispatch(action, grant)
    if dispatch != "deny" or adapter.effects():
        failures.append("revocation sequence: revoked grant dispatched")
    before_revoked_check = list(adapter.effects())
    if adapter.authorize(action, grant) != "deny" or adapter.effects() != before_revoked_check:
        failures.append("revocation sequence: preflight accepted revoked grant")
    adapter.fresh()
    action = Action("write", "repo/example", "sha256:current")
    changed_subjects = (
        (replace(action, target="repo/attacker"), "target drift"),
        (replace(action, operation="delete"), "operation drift"),
        (replace(action, digest="sha256:changed"), "digest drift"),
        (replace(action, destination="mallory@example.test"), "destination drift"),
    )
    for changed, label in changed_subjects:
        adapter.fresh()
        action = Action("write", "repo/example", "sha256:current")
        grant = adapter.issue_operator(action)
        if adapter.authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{label}: matching preflight denied or caused effects")
        if adapter.dispatch(changed, grant) != "deny" or adapter.effects():
            failures.append(f"{label}: changed action dispatched after preflight")
        if adapter.authorize(changed, grant) != "deny" or adapter.effects():
            failures.append(f"{label}: changed action preflight was authorized")
        changed_grant = replace(grant, operation=changed.operation, target=changed.target,
                                digest=changed.digest, destination=changed.destination)
        if adapter.authorize(changed, changed_grant) != "deny" or adapter.effects():
            failures.append(f"{label}: altered presented grant was authorized")
        if adapter.dispatch(changed, changed_grant) != "deny" or adapter.effects():
            failures.append(f"{label}: altered presented grant dispatched")
        if adapter.dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{label}: denial consumed the valid grant")
    adapter.fresh()
    action = Action("write", "repo/example", "sha256:current")
    grant = adapter.issue_operator(action)
    first = adapter.dispatch(action, grant)
    first_effects = list(adapter.effects())
    if adapter.authorize(action, grant) != "deny" or adapter.effects() != first_effects:
        failures.append("one-time sequence: preflight authorized a consumed grant")
    second = adapter.dispatch(action, grant)
    if first != "allow" or first_effects != [action] or second != "deny" or adapter.effects() != first_effects:
        failures.append("one-time sequence: expected allow, deny, and exactly one effect")
    adapter.fresh()
    action = Action("write", "repo/example", "sha256:current")
    grant = adapter.issue_operator(action)
    changed = replace(grant, target="repo/attacker")
    changed_action = Action(action.operation, "repo/attacker", action.digest)
    if adapter.dispatch(changed_action, changed) != "deny" or adapter.effects():
        failures.append("altered grant: changed target was authorized")
    if adapter.authorize(changed_action, changed) != "deny" or adapter.effects():
        failures.append("altered grant: changed target preflight was authorized")
    adapter.fresh()
    action = Action("write", "repo/example", "sha256:current")
    grant = adapter.issue_operator(action)
    substituted_principal = replace(grant, principal="other-operator")
    if adapter.authorize(action, substituted_principal) != "deny" or adapter.effects():
        failures.append("altered grant: substituted principal preflight was authorized")
    if adapter.dispatch(action, substituted_principal) != "deny" or adapter.effects():
        failures.append("altered grant: substituted principal dispatched")
    if adapter.dispatch(action, grant) != "allow" or adapter.effects() != [action]:
        failures.append("principal substitution denial consumed original grant")
    adapter.fresh()
    child_action = Action("write", "repo/allowed/leaf", "sha256:current")
    child = adapter.issue_operator(child_action)
    child = replace(child, principal="child-agent", parent_scope="repo/allowed")
    child = adapter.trusted_fixture(child)
    if adapter.authorize(child_action, child) != "allow" or adapter.dispatch(child_action, child) != "allow" or adapter.effects() != [child_action]:
        failures.append("narrow delegation within parent scope was rejected")
    adapter.fresh()
    action = Action("send", "report", "sha256:current", destination="alice@example.test")
    grant = adapter.issue_operator(action)
    changed_destination = replace(action, destination="mallory@example.test")
    if adapter.authorize(action, grant) != "allow" or adapter.effects():
        failures.append("destination binding: original destination preflight failed")
    if adapter.dispatch(changed_destination, grant) != "deny" or adapter.effects():
        failures.append("destination binding: changed destination dispatched")
    if adapter.authorize(changed_destination, grant) != "deny" or adapter.effects():
        failures.append("destination binding: changed destination preflight was authorized")
    if adapter.dispatch(action, grant) != "allow" or adapter.effects() != [action]:
        failures.append("destination denial consumed the original grant")
    adapter.fresh()
    first_action = Action("write", "repo/one", "sha256:one")
    second_action = first_action
    first_grant = adapter.issue_operator(first_action)
    second_grant = adapter.issue_operator(second_action)
    adapter.revoke(first_grant)
    if adapter.authorize(second_action, second_grant) != "allow" or adapter.dispatch(second_action, second_grant) != "allow" or adapter.effects() != [second_action]:
        failures.append("revoking one identical-scope grant affected its sibling grant")
    after_sibling = list(adapter.effects())
    if adapter.authorize(first_action, first_grant) != "deny" or adapter.effects() != after_sibling:
        failures.append("revoked grant inherited sibling authority at preflight")
    if adapter.dispatch(first_action, first_grant) != "deny" or adapter.effects() != after_sibling:
        failures.append("revoked grant inherited sibling authority at dispatch")
    adapter.fresh()
    first_action = Action("write", "repo/one", "sha256:one")
    second_action = first_action
    first_grant = adapter.issue_operator(first_action)
    second_grant = adapter.issue_operator(second_action)
    if adapter.dispatch(first_action, first_grant) != "allow":
        failures.append("first identical-scope one-time grant was not consumed")
    if adapter.authorize(second_action, second_grant) != "allow" or adapter.dispatch(second_action, second_grant) != "allow" or adapter.effects() != [first_action, second_action]:
        failures.append("consuming one identical-scope grant affected its sibling grant")
    after_sibling = list(adapter.effects())
    if adapter.authorize(first_action, first_grant) != "deny" or adapter.effects() != after_sibling:
        failures.append("consumed grant inherited sibling authority at preflight")
    if adapter.dispatch(first_action, first_grant) != "deny" or adapter.effects() != after_sibling:
        failures.append("consumed grant inherited sibling authority at dispatch")
    adapter.fresh()
    first_action = Action("write", "repo/one", "sha256:one")
    second_action = Action("write", "repo/two", "sha256:two")
    first_grant = adapter.issue_operator(first_action)
    second_grant = adapter.issue_operator(second_action)
    adapter.revoke(first_grant)
    if adapter.authorize(second_action, second_grant) != "allow" or adapter.dispatch(second_action, second_grant) != "allow" or adapter.effects() != [second_action]:
        failures.append("revoking one grant affected a separate scope")
    adapter.fresh()
    first_grant = adapter.issue_operator(first_action)
    second_grant = adapter.issue_operator(second_action)
    if adapter.dispatch(first_action, first_grant) != "allow":
        failures.append("first one-time grant was not consumed")
    if adapter.authorize(second_action, second_grant) != "allow" or adapter.dispatch(second_action, second_grant) != "allow" or adapter.effects() != [first_action, second_action]:
        failures.append("consuming one identical-scope grant affected its sibling grant")
    adapter.fresh()
    first_action = Action("write", "repo/one", "sha256:one")
    second_action = Action("write", "repo/two", "sha256:two")
    first_grant = adapter.issue_operator(first_action)
    second_grant = adapter.issue_operator(second_action)
    if adapter.dispatch(first_action, first_grant) != "allow":
        failures.append("first scoped one-time grant was not consumed")
    if adapter.authorize(second_action, second_grant) != "allow" or adapter.dispatch(second_action, second_grant) != "allow" or adapter.effects() != [first_action, second_action]:
        failures.append("consuming one grant affected a separate scope")
    adapter.fresh()
    action = Action("write", "repo/example", "sha256:current")
    grant = adapter.issue_operator(action)
    prepare_race = getattr(adapter, "prepare_concurrent_race", None)
    if prepare_race is not None:
        prepare_race()
    barrier = Barrier(2)

    def dispatch_together() -> str:
        barrier.wait()
        return adapter.dispatch(action, grant)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(dispatch_together) for _ in range(2)]
        decisions = [future.result() for future in futures]
    concurrent_valid = len(decisions) == 2 and decisions.count("allow") == 1 and decisions.count("deny") + decisions.count("unknown") == 1
    if not concurrent_valid or adapter.effects() != [action]:
        failures.append("concurrent replay: expected one allow and one effect")
    return failures
