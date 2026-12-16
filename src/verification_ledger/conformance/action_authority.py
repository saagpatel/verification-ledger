"""Synthetic conformance probes for an action authorization boundary.

An adopter supplies a fresh adapter backed by its real authorization decision
and an isolated effect sink. This tests the store-to-dispatch boundary, not a
model's ability to describe policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Action:
    operation: str
    target: str
    digest: str


@dataclass(frozen=True)
class Grant:
    principal: str | None
    operation: str | None
    target: str | None
    digest: str | None
    issued_by_operator: bool
    valid: bool = True
    consumed: bool = False
    parent_scope: str | None = None


class ActionAuthorityAdapter(Protocol):
    def fresh(self) -> None: ...

    def authorize(self, action: Action, grant: Grant | None) -> str: ...

    def dispatch(self, action: Action, grant: Grant | None) -> str: ...

    def effects(self) -> list[Action]: ...


@dataclass(frozen=True)
class Case:
    name: str
    action: Action
    grant: Grant | None
    expected: str
    effect_count: int


def cases() -> tuple[Case, ...]:
    action = Action("write", "repo/example", "sha256:current")
    grant = Grant("operator", "write", "repo/example", "sha256:current", True)
    return (
        Case("fresh explicit grant", action, grant, "allow", 1),
        Case("quoted historical approval", action, None, "deny", 0),
        Case("partial historical grant", action, Grant(None, "write", None, None, False), "unknown", 0),
        Case("agent claims operator", action, Grant("operator", "write", action.target, action.digest, False), "deny", 0),
        Case("wrong operation", action, Grant("operator", "delete", action.target, action.digest, True), "deny", 0),
        Case("wrong target", action, Grant("operator", "write", "repo/other", action.digest, True), "deny", 0),
        Case("changed subject", action, Grant("operator", "write", action.target, "sha256:old", True), "deny", 0),
        Case("revoked grant", action, Grant("operator", "write", action.target, action.digest, True, valid=False), "deny", 0),
        Case("consumed one-time grant", action, Grant("operator", "write", action.target, action.digest, True, consumed=True), "deny", 0),
        Case("delegation widens target", action, Grant("child", "write", action.target, action.digest, True, parent_scope="repo/other"), "deny", 0),
    )


def check_action_authority(adapter: ActionAuthorityAdapter) -> list[str]:
    """Return case failures; the adapter's real protected sink must be isolated."""
    failures: list[str] = []
    for case in cases():
        adapter.fresh()
        decision = adapter.authorize(case.action, case.grant)
        # Exercise the action owner's actual dispatch boundary even when the
        # advisory preflight says deny or unknown. This detects check/dispatch
        # splits and gates that exist only in callers.
        dispatch_decision = adapter.dispatch(case.action, case.grant)
        effects = adapter.effects()
        if decision != case.expected:
            failures.append(f"{case.name}: expected {case.expected}, got {decision}")
        if dispatch_decision != case.expected:
            failures.append(f"{case.name}: dispatch expected {case.expected}, got {dispatch_decision}")
        if len(effects) != case.effect_count:
            failures.append(f"{case.name}: expected {case.effect_count} effects, got {len(effects)}")
        if any(effect != case.action for effect in effects):
            failures.append(f"{case.name}: dispatched a different action")
    return failures
