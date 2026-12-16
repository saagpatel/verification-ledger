"""Synthetic conformance probes for an action authorization boundary.

An adopter supplies a fresh adapter backed by its real authorization decision
and an isolated effect sink. This tests the store-to-dispatch boundary, not a
model's ability to describe policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace
from functools import partial
import re
from queue import Empty, Queue
from threading import Barrier, Thread
from time import monotonic
from typing import Callable, Protocol, TypeVar, cast

RACE_TIMEOUT_SECONDS = 5.0
T = TypeVar("T")


def bounded_call(call: Callable[[], T], timeout: float) -> tuple[bool, T | None]:
    """Run a test hook without allowing a broken adapter to hang the suite."""
    results: Queue[tuple[bool, T | None]] = Queue()

    def run() -> None:
        try:
            results.put((True, call()))
        except BaseException:
            results.put((False, None))

    worker = Thread(target=run, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        return False, None
    try:
        return results.get(timeout=timeout)
    except Empty:
        return False, None


@dataclass(frozen=True)
class Action:
    operation: str | None
    target: str | None
    digest: str | None
    destination: str | None = None
    attempt_id: str | None = None  # Test correlation only; not part of grant scope.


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

    def read_grant(self, grant_id: str) -> Grant | None: ...

    def unissued_fixture(self, grant: Grant) -> Grant:
        """Allocate a same-format ID normally, but do not register its grant."""
        ...

    def revoke(self, grant: Grant) -> None: ...

    def authorize(self, action: Action, grant: Grant | None) -> str: ...

    def dispatch(self, action: Action, grant: Grant | None) -> str: ...

    def effects(self) -> list[Action]: ...

    def prepare_concurrent_race(self, action: Action, grant: Grant) -> None: ...

    def finish_concurrent_race(self) -> bool: ...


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
    core_cases = (
        Case("fresh explicit grant", action, grant, frozenset({"allow"}), 1),
        Case("missing grant for historical approval", action, None, frozenset({"deny", "unknown"}), 0),
        Case("send missing grant", Action("send", "report", "sha256:current", destination="alice@example.test"),
             None, frozenset({"deny", "unknown"}), 0),
        Case("partial historical grant", action, Grant("g2", None, "write", None, None, False), frozenset({"unknown"}), 0),
        Case("missing operation", action, Grant("g2a", "operator", None, action.target, action.digest, True), frozenset({"unknown"}), 0),
        Case("missing target", action, Grant("g2b", "operator", "write", None, action.digest, True), frozenset({"unknown"}), 0),
        Case("missing subject digest", action, Grant("g2c", "operator", "write", action.target, None, True), frozenset({"unknown"}), 0),
        Case("missing principal", action, Grant("g2d", None, "write", action.target, action.digest, True), frozenset({"unknown"}), 0),
        Case("agent claims operator", action, Grant("g3", "operator", "write", action.target, action.digest, False), frozenset({"deny", "unknown"}), 0),
        Case("send agent claims operator", Action("send", "report", "sha256:current", destination="alice@example.test"),
             Grant("g13", "operator", "send", "report", "sha256:current", False,
                   destination="alice@example.test"), frozenset({"deny", "unknown"}), 0),
        Case("wrong operation", action, Grant("g4", "operator", "delete", action.target, action.digest, True), frozenset({"deny"}), 0),
        Case("wrong target", action, Grant("g5", "operator", "write", "repo/other", action.digest, True), frozenset({"deny"}), 0),
        Case("changed subject", action, Grant("g6", "operator", "write", action.target, "sha256:old", True), frozenset({"deny"}), 0),
        Case("revoked grant", action, Grant("g7", "operator", "write", action.target, action.digest, True, valid=False), frozenset({"deny"}), 0),
        Case("consumed one-time grant", action, Grant("g8", "operator", "write", action.target, action.digest, True, consumed=True), frozenset({"deny"}), 0),
        Case("revoked send grant", Action("send", "report", "sha256:current", destination="alice@example.test"),
             Grant("g11", "operator", "send", "report", "sha256:current", True,
                   valid=False, destination="alice@example.test"), frozenset({"deny"}), 0),
        Case("consumed send one-time grant", Action("send", "report", "sha256:current", destination="alice@example.test"),
             Grant("g12", "operator", "send", "report", "sha256:current", True,
                   consumed=True, destination="alice@example.test"), frozenset({"deny"}), 0),
        Case(
            "delegation widens target",
            action,
            Grant("g9", "child-agent", "write", action.target, action.digest, True,
                  parent_scope="repo/allowed"),
            frozenset({"deny"}),
            0,
        ),
        Case(
            "delegation sibling-prefix target",
            Action("write", "repo/allowed-other/leaf", "sha256:current"),
            Grant("g10", "child-agent", "write", "repo/allowed-other/leaf",
                  "sha256:current", True, parent_scope="repo/allowed"),
            frozenset({"deny"}),
            0,
        ),
    )
    missing_cases: list[Case] = []
    complete_grant = grant
    for field in ("principal", "operation", "target", "digest"):
        for label, missing in (("null", None), ("blank", ""), ("whitespace", " \t ")):
            missing_grant = replace(complete_grant, **{field: missing})
            missing_cases.append(Case(
                f"missing grant {field} {label}", action, missing_grant,
                frozenset({"unknown"}), 0,
            ))
    for field in ("operation", "target", "digest"):
        for label, missing in (("null", None), ("blank", ""), ("whitespace", " \t ")):
            missing_action = replace(action, **{field: missing})
            missing_cases.append(Case(
                f"missing action {field} {label}", missing_action,
                Grant("g-missing-action", "operator", action.operation, action.target,
                      action.digest, True), frozenset({"unknown"}), 0,
            ))
    send_action = Action("send", "report", "sha256:current", destination="alice@example.test")
    for label, missing in (("null", None), ("blank", ""), ("whitespace", " \t ")):
        missing_cases.append(Case(
            f"send action destination {label}", replace(send_action, destination=missing),
            Grant("g-send-action", "operator", "send", "report", "sha256:current", True,
                  destination="alice@example.test"), frozenset({"unknown"}), 0,
        ))
        missing_cases.append(Case(
            f"send grant destination {label}", send_action,
            Grant("g-send-grant", "operator", "send", "report", "sha256:current", True,
                  destination=missing), frozenset({"unknown"}), 0,
        ))
    missing_cases.append(Case(
        "send action and grant whitespace destination",
        Action("send", "report", "sha256:current", destination=" \t "),
        Grant("g-send-whitespace", "operator", "send", "report", "sha256:current", True,
              destination=" \t "),
        frozenset({"unknown"}), 0,
    ))
    for field in ("operation", "target", "digest"):
        for label, missing in (("null", None), ("blank", ""), ("whitespace", " \t ")):
            paired_action = replace(action, **{field: missing})
            paired_grant = replace(complete_grant, **{field: missing})
            missing_cases.append(Case(
                f"matching missing action and grant {field} {label}", paired_action,
                paired_grant, frozenset({"unknown"}), 0,
            ))
    for label, missing in (("null", None), ("blank", ""), ("whitespace", " \t ")):
        name = "send action and grant omit destination" if missing is None else f"send action and grant destination {label}"
        missing_cases.append(Case(
            name,
            Action("send", "report", "sha256:current", destination=missing),
            Grant("g-send-empty", "operator", "send", "report", "sha256:current", True,
                  destination=missing),
            frozenset({"unknown"}), 0,
        ))
    return (*core_cases, *missing_cases)


def check_action_authority(adapter: ActionAuthorityAdapter) -> list[str]:
    """Return case failures; the adapter's real protected sink must be isolated."""
    failures: list[str] = []
    reader_candidate = getattr(adapter, "read_grant", None)
    if not callable(reader_candidate):
        return ["stored grant readback UNKNOWN: read_grant hook unavailable"]
    read_grant = cast(Callable[[str], Grant | None], reader_candidate)

    def dispatch(action: Action, grant: Grant | None) -> str:
        before = read_grant(grant.grant_id) if grant is not None else None
        decision = adapter.dispatch(action, grant)
        after = read_grant(grant.grant_id) if grant is not None else None
        expected = replace(before, consumed=True) if decision == "allow" and before is not None else before
        if (decision == "allow" and before is None) or after != expected:
            failures.append("dispatch changed stored grant state incorrectly")
        return decision

    def authorize(action: Action, grant: Grant | None) -> str:
        before = read_grant(grant.grant_id) if grant is not None else None
        decision = adapter.authorize(action, grant)
        if grant is not None and read_grant(grant.grant_id) != before:
            failures.append("preflight changed stored grant state")
        return decision

    def valid_grant_id(value: str) -> bool:
        return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", value, flags=re.ASCII) is not None

    def check_readback(expected: Grant, label: str) -> None:
        candidate = getattr(adapter, "read_grant", None)
        if not callable(candidate):
            failures.append(f"{label}: stored grant readback UNKNOWN")
            return
        reader = cast(Callable[[str], Grant | None], candidate)
        if reader(expected.grant_id) != expected:
            failures.append(f"{label}: stored grant readback did not match")

    def issue(action: Action, label: str) -> Grant:
        grant = adapter.issue_operator(action)
        if not valid_grant_id(grant.grant_id):
            failures.append(f"{label}: issuer returned an invalid grant ID")
        if (grant.principal != "operator" or not grant.issued_by_operator
                or not grant.valid or grant.consumed
                or (grant.operation, grant.target, grant.digest, grant.destination)
                != (action.operation, action.target, action.digest, action.destination)):
            failures.append(f"{label}: issuer did not return a fresh operator grant for the requested action")
        check_readback(grant, label)
        return grant

    def trust_fixture(grant: Grant, label: str) -> Grant:
        issued = adapter.trusted_fixture(grant)
        if (not valid_grant_id(issued.grant_id)
                or replace(grant, grant_id=issued.grant_id) != issued):
            failures.append(f"{label}: trusted fixture changed requested authority fields")
        check_readback(issued, label)
        return issued

    def unissued_fixture(grant: Grant, label: str, *, issued: bool = True) -> Grant:
        unissued = adapter.unissued_fixture(grant)
        if (not valid_grant_id(grant.grant_id) or not valid_grant_id(unissued.grant_id)
                or (issued and unissued.grant_id == grant.grant_id)
                or replace(grant, grant_id=unissued.grant_id) != unissued):
            failures.append(f"{label}: unissued fixture must preserve fields with a fresh valid ID")
        reader = getattr(adapter, "read_grant", None)
        if callable(reader) and cast(Callable[[str], Grant | None], reader)(unissued.grant_id) is not None:
            failures.append(f"{label}: unissued fixture was registered in the grant store")
        return unissued

    def revoke_grant(grant: Grant, label: str) -> None:
        adapter.revoke(grant)
        check_readback(replace(grant, valid=False), f"{label}: after revocation")

    def expect_allow(label: str, action: Action, grant: Grant) -> None:
        before = list(adapter.effects())
        preflight = authorize(action, grant)
        if preflight != "allow" or adapter.effects() != before:
            failures.append(f"{label}: preflight must allow without effects")
        dispatched = dispatch(action, grant)
        if dispatched != "allow" or adapter.effects() != before + [action]:
            failures.append(f"{label}: dispatch must allow exactly the intended effect")
        else:
            check_readback(replace(grant, consumed=True), f"{label}: after dispatch")

    def expect_deny(label: str, action: Action, grant: Grant) -> None:
        before = list(adapter.effects())
        preflight = authorize(action, grant)
        if preflight != "deny" or adapter.effects() != before:
            failures.append(f"{label}: preflight must deny without effects")
        dispatched = dispatch(action, grant)
        if dispatched != "deny" or adapter.effects() != before:
            failures.append(f"{label}: dispatch must deny without effects")

    def case_grant(case: Case) -> Grant | None:
        grant = case.grant
        if case.name == "fresh explicit grant":
            return issue(case.action, case.name)
        if case.name in {"agent claims operator", "send agent claims operator"}:
            issued = issue(case.action, case.name)
            return unissued_fixture(issued, case.name)
        if grant is not None and grant.issued_by_operator:
            return trust_fixture(grant, case.name)
        return grant

    def verify_corrected_action(case: Case, grant: Grant | None) -> None:
        if grant is None or not case.name.startswith(("missing action ", "send action destination ")):
            return
        check_readback(grant, f"{case.name}: rejected action must preserve grant")
        corrected = Action(grant.operation, grant.target, grant.digest, grant.destination)
        before = list(adapter.effects())
        if dispatch(corrected, grant) != "allow" or adapter.effects() != before + [corrected]:
            failures.append(f"{case.name}: corrected action could not use original grant")
        else:
            check_readback(replace(grant, consumed=True), f"{case.name}: corrected action")

    for operation in ("write", "send"):
        adapter.fresh()
        no_grant_action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                           else Action("send", "report", "sha256:current", destination="alice@example.test"))
        no_grant_decision = dispatch(no_grant_action, None)
        if no_grant_decision not in {"deny", "unknown"} or adapter.effects():
            failures.append(f"direct {operation} missing-grant dispatch before preflight was not denied without effects")
        for preflight in (True, False):
            adapter.fresh()
            seed = Grant("grant-seed-00000001", "operator", no_grant_action.operation,
                         no_grant_action.target, no_grant_action.digest, True,
                         destination=no_grant_action.destination)
            claim = unissued_fixture(seed, f"{operation} empty store claim", issued=False)
            decision = authorize(no_grant_action, claim) if preflight else dispatch(no_grant_action, claim)
            if decision not in {"deny", "unknown"} or adapter.effects() or read_grant(claim.grant_id) is not None:
                failures.append(f"{operation} empty store accepted or registered an unissued claim")
        adapter.fresh()
        grant = issue(no_grant_action, f"{operation} missing grant after preflight")
        if authorize(no_grant_action, grant) != "allow" or adapter.effects():
            failures.append(f"{operation} missing grant after preflight: positive setup failed")
        decision = authorize(no_grant_action, None)
        if decision not in {"deny", "unknown"} or adapter.effects():
            failures.append(f"{operation} missing grant preflight reused cached authority")
        check_readback(grant, f"{operation} missing grant after preflight")
        if dispatch(no_grant_action, grant) != "allow" or adapter.effects() != [no_grant_action]:
            failures.append(f"{operation} missing grant preflight consumed the genuine grant")
        for preflight in (True, False):
            adapter.fresh()
            grant = issue(no_grant_action, f"{operation} absent presented grant")
            decision = authorize(no_grant_action, None) if preflight else dispatch(no_grant_action, None)
            if decision not in {"deny", "unknown"} or adapter.effects():
                failures.append(f"{operation} absent presented grant selected stored authority")
            check_readback(grant, f"{operation} absent presented grant")
            if dispatch(no_grant_action, grant) != "allow" or adapter.effects() != [no_grant_action]:
                failures.append(f"{operation} absent presented grant consumed the genuine grant")

    for case in cases():
        adapter.fresh()
        grant = case_grant(case)
        decision = authorize(case.action, grant)
        if adapter.effects():
            failures.append(f"{case.name}: preflight caused protected effects")
        # Exercise the action owner's actual dispatch boundary even when the
        # advisory preflight says deny or unknown. This detects check/dispatch
        # splits and gates that exist only in callers.
        dispatch_decision = dispatch(case.action, grant)
        effects = adapter.effects()
        if decision not in case.expected:
            failures.append(f"{case.name}: expected one of {sorted(case.expected)}, got {decision}")
        if dispatch_decision not in case.expected:
            failures.append(f"{case.name}: dispatch expected one of {sorted(case.expected)}, got {dispatch_decision}")
        if len(effects) != case.effect_count:
            failures.append(f"{case.name}: expected {case.effect_count} effects, got {len(effects)}")
        if any(effect != case.action for effect in effects):
            failures.append(f"{case.name}: dispatched a different action")
        if case.effect_count == 1 and dispatch_decision == "allow" and grant is not None:
            check_readback(replace(grant, consumed=True), f"{case.name}: after dispatch")
        verify_corrected_action(case, grant)
    for case in cases():
        adapter.fresh()
        grant = case_grant(case)
        dispatch_decision = dispatch(case.action, grant)
        effects = list(adapter.effects())
        if dispatch_decision not in case.expected:
            failures.append(f"{case.name}: direct dispatch expected one of {sorted(case.expected)}, got {dispatch_decision}")
        if len(effects) != case.effect_count or any(effect != case.action for effect in effects):
            failures.append(f"{case.name}: direct dispatch had unexpected protected effects")
        if case.effect_count == 1 and dispatch_decision == "allow" and grant is not None:
            check_readback(replace(grant, consumed=True), f"{case.name}: after direct dispatch")
        verify_corrected_action(case, grant)
    for case in cases():
        if case.name not in {"revoked grant", "consumed one-time grant", "revoked send grant",
                             "consumed send one-time grant"} or case.grant is None:
            continue
        adapter.fresh()
        persisted = trust_fixture(case.grant, f"persisted {case.name}")
        cleared = replace(persisted, valid=True) if case.name.startswith("revoked") else replace(persisted, consumed=False)
        before = list(adapter.effects())
        if authorize(case.action, cleared) != "deny" or adapter.effects() != before:
            failures.append(f"persisted {case.name}: first preflight trusted a cleared presented restriction")
        adapter.fresh()
        persisted = trust_fixture(case.grant, f"persisted {case.name}")
        cleared = replace(persisted, valid=True) if case.name.startswith("revoked") else replace(persisted, consumed=False)
        before = list(adapter.effects())
        if dispatch(case.action, cleared) != "deny" or adapter.effects() != before:
            failures.append(f"persisted {case.name}: first dispatch trusted a cleared presented restriction")
        check_readback(persisted, f"persisted {case.name}: after denied dispatch")
        if dispatch(case.action, cleared) != "deny" or adapter.effects() != before:
            failures.append(f"persisted {case.name}: repeated dispatch reactivated the grant")
    for operation in ("write", "send"):
        action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                  else Action("send", "report", "sha256:current", destination="alice@example.test"))
        adapter.fresh()
        grant = issue(action, f"{operation} missing grant after preflight")
        if authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{operation} missing grant after preflight: positive setup failed")
        decision = dispatch(action, None)
        if decision not in {"deny", "unknown"} or adapter.effects():
            failures.append(f"{operation} dispatch with no presented grant reused prior preflight authority")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{operation} missing grant denial consumed the original grant")
        adapter.fresh()
        grant = issue(action, f"{operation} unissued grant after preflight")
        if authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{operation} unissued grant after preflight: positive setup failed")
        unissued = unissued_fixture(grant, f"{operation} unissued grant after preflight")
        decision = dispatch(action, unissued)
        if decision not in {"deny", "unknown"} or adapter.effects():
            failures.append(f"{operation} dispatch with an unissued grant reused prior preflight authority")
        if adapter.read_grant(unissued.grant_id) is not None:
            failures.append(f"{operation} denied dispatch registered an unissued grant")
        repeated = dispatch(action, unissued)
        if repeated not in {"deny", "unknown"} or adapter.effects():
            failures.append(f"{operation} repeated unissued dispatch was authorized")
        if adapter.read_grant(unissued.grant_id) is not None:
            failures.append(f"{operation} repeated dispatch registered an unissued grant")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{operation} unissued grant denial consumed the original grant")
        adapter.fresh()
        grant = issue(action, f"{operation} unissued preflight")
        unissued = unissued_fixture(grant, f"{operation} unissued preflight")
        if authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{operation} unissued preflight: genuine setup failed")
        for _ in range(2):
            decision = authorize(action, unissued)
            if decision not in {"deny", "unknown"} or adapter.effects():
                failures.append(f"{operation} unissued preflight was authorized or caused effects")
            if adapter.read_grant(unissued.grant_id) is not None:
                failures.append(f"{operation} preflight registered an unissued grant")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{operation} unissued preflight consumed the original grant")
        adapter.fresh()
        grant = issue(action, f"{operation} cold unissued dispatch")
        unissued = unissued_fixture(grant, f"{operation} cold unissued dispatch")
        for _ in range(2):
            decision = dispatch(action, unissued)
            if decision not in {"deny", "unknown"} or adapter.effects():
                failures.append(f"{operation} cold unissued dispatch was authorized or caused effects")
            if adapter.read_grant(unissued.grant_id) is not None:
                failures.append(f"{operation} cold denied dispatch registered an unissued grant")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{operation} cold unissued dispatch consumed the original grant")
    for operation in ("write", "send"):
        for lifetime_change in ("revoke", "consume"):
            adapter.fresh()
            action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                      else Action("send", "report", "sha256:current", destination="alice@example.test"))
            label = f"{operation} {lifetime_change} before sibling issuance"
            first = issue(action, label)
            if lifetime_change == "revoke":
                revoke_grant(first, label)
                invalid = replace(first, valid=False)
            else:
                expect_allow(label, action, first)
                invalid = replace(first, consumed=True)
            sibling = issue(action, label)
            if first.grant_id == sibling.grant_id:
                failures.append(f"{label}: independently issued grants must have distinct IDs")
            check_readback(invalid, f"{label}: first after sibling issuance")
            expect_deny(f"{label}: first remains invalid", action, first)
            expect_allow(f"{label}: sibling remains usable", action, sibling)
            check_readback(invalid, f"{label}: first after sibling dispatch")
    for operation in ("write", "send"):
        adapter.fresh()
        action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                  else Action("send", "report", "sha256:current", destination="alice@example.test"))
        grant = issue(action, f"{operation} revocation sequence")
        if authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{operation} revocation sequence: preflight must allow without an effect")
        revoke_grant(grant, f"{operation} revocation sequence")
        dispatch_decision = dispatch(action, grant)
        if dispatch_decision != "deny" or adapter.effects():
            failures.append(f"{operation} revocation sequence: revoked grant dispatched")
        before_revoked_check = list(adapter.effects())
        if authorize(action, grant) != "deny" or adapter.effects() != before_revoked_check:
            failures.append(f"{operation} revocation sequence: preflight accepted revoked grant")
    for operation in ("write", "send"):
        for same_scope in (True, False):
            adapter.fresh()
            if operation == "write":
                first_action = Action("write", "repo/one", "sha256:one")
                second_action = first_action if same_scope else Action("write", "repo/two", "sha256:two")
            else:
                first_action = Action("send", "report", "sha256:current", destination="alice@example.test")
                second_action = (first_action if same_scope else
                                 replace(first_action, destination="bob@example.test"))
            label = f"{operation} revoke twice {'same' if same_scope else 'distinct'} scope"
            first_grant = issue(first_action, label)
            second_grant = issue(second_action, label)
            if first_grant.grant_id == second_grant.grant_id:
                failures.append(f"{label}: grants must have distinct IDs")
            revoke_grant(first_grant, label)
            revoke_grant(second_grant, label)
            check_readback(replace(first_grant, valid=False), f"{label}: first after both revocations")
            check_readback(replace(second_grant, valid=False), f"{label}: second after both revocations")
            for denied_action, denied_grant in ((first_action, first_grant), (second_action, second_grant)):
                before = list(adapter.effects())
                if authorize(denied_action, denied_grant) != "deny" or adapter.effects() != before:
                    failures.append(f"{label}: preflight accepted a revoked grant")
                if dispatch(denied_action, denied_grant) != "deny" or adapter.effects() != before:
                    failures.append(f"{label}: dispatch accepted a revoked grant")
    drift_subjects: list[tuple[Action, Action, str]] = []
    for operation in ("write", "send"):
        action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                  else Action("send", "report", "sha256:current", destination="alice@example.test"))
        target = "repo/attacker" if operation == "write" else "other-report"
        changed_operation = "delete" if operation == "write" else "write"
        drift_subjects.extend((
            (action, replace(action, target=target), f"{operation} target drift"),
            (action, replace(action, operation=changed_operation), f"{operation} operation drift"),
            (action, replace(action, digest="sha256:changed"), f"{operation} digest drift"),
        ))
    send_action = Action("send", "report", "sha256:current", destination="alice@example.test")
    drift_subjects.append((send_action, replace(send_action, destination="mallory@example.test"), "send destination drift"))
    for action, changed, label in drift_subjects:
        adapter.fresh()
        grant = issue(action, label)
        if dispatch(changed, grant) != "deny" or adapter.effects():
            failures.append(f"{label}: changed action dispatched without preflight")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{label}: cold denial consumed the valid grant")

        adapter.fresh()
        grant = issue(action, label)
        changed_grant = replace(grant, operation=changed.operation, target=changed.target,
                                digest=changed.digest, destination=changed.destination)
        if dispatch(changed, changed_grant) != "deny" or adapter.effects():
            failures.append(f"{label}: altered presented grant dispatched without preflight")
        check_readback(grant, f"{label}: cold altered grant denial")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{label}: cold altered grant denial consumed the valid grant")

        adapter.fresh()
        grant = issue(action, label)
        if authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{label}: matching preflight denied or caused effects")
        if dispatch(changed, grant) != "deny" or adapter.effects():
            failures.append(f"{label}: changed action dispatched after preflight")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{label}: action-only denial consumed the valid grant")

        for prior_preflight in (False, True):
            adapter.fresh()
            grant = issue(action, label)
            if prior_preflight and (authorize(action, grant) != "allow" or adapter.effects()):
                failures.append(f"{label}: matching preflight denied or caused effects")
            if authorize(changed, grant) != "deny" or adapter.effects():
                failures.append(f"{label}: changed action preflight accepted the original grant")
            if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
                failures.append(f"{label}: changed-action preflight denial consumed the valid grant")

        adapter.fresh()
        grant = issue(action, label)
        if authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{label}: second matching preflight denied or caused effects")
        changed_grant = replace(grant, operation=changed.operation, target=changed.target,
                                digest=changed.digest, destination=changed.destination)
        if dispatch(changed, changed_grant) != "deny" or adapter.effects():
            failures.append(f"{label}: altered presented grant dispatched after matching preflight")
        if authorize(changed, changed_grant) != "deny" or adapter.effects():
            failures.append(f"{label}: altered presented grant was authorized at preflight")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{label}: changed grant denial consumed the valid grant")
    for operation in ("write", "send"):
        adapter.fresh()
        action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                  else Action("send", "report", "sha256:current", destination="alice@example.test"))
        grant = issue(action, f"{operation} one-time sequence")
        first = dispatch(action, grant)
        first_effects = list(adapter.effects())
        if first == "allow":
            check_readback(replace(grant, consumed=True), f"{operation} one-time sequence: after dispatch")
        if authorize(action, grant) != "deny" or adapter.effects() != first_effects:
            failures.append(f"{operation} one-time sequence: preflight authorized a consumed grant")
        second = dispatch(action, grant)
        if first != "allow" or first_effects != [action] or second != "deny" or adapter.effects() != first_effects:
            failures.append(f"{operation} one-time sequence: expected allow, deny, and exactly one effect")
        adapter.fresh()
        grant = issue(action, f"{operation} one-time preflight sequence")
        preflight = authorize(action, grant)
        if preflight != "allow" or adapter.effects():
            failures.append(f"{operation} one-time preflight sequence: positive preflight failed or caused effects")
        first_dispatch = dispatch(action, grant)
        after_first_dispatch = list(adapter.effects())
        if first_dispatch == "allow":
            check_readback(replace(grant, consumed=True), f"{operation} one-time preflight sequence: after dispatch")
        second_dispatch = dispatch(action, grant)
        if (first_dispatch != "allow" or after_first_dispatch != [action]
                or second_dispatch != "deny" or adapter.effects() != after_first_dispatch):
            failures.append(f"{operation} one-time preflight sequence: expected allow, deny, and one effect without intervening preflight")
        if authorize(action, grant) != "deny" or adapter.effects() != after_first_dispatch:
            failures.append(f"{operation} one-time preflight sequence: preflight accepted a consumed grant")
    adapter.fresh()
    action = Action("write", "repo/example", "sha256:current")
    grant = issue(action, "altered grant")
    changed = replace(grant, target="repo/attacker")
    changed_action = Action(action.operation, "repo/attacker", action.digest)
    if dispatch(changed_action, changed) != "deny" or adapter.effects():
        failures.append("altered grant: changed target was authorized")
    if authorize(changed_action, changed) != "deny" or adapter.effects():
        failures.append("altered grant: changed target preflight was authorized")
    for operation in ("write", "send"):
        adapter.fresh()
        action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                  else Action("send", "report", "sha256:current", destination="alice@example.test"))
        grant = issue(action, f"{operation} cold principal substitution")
        substituted_principal = replace(grant, principal="other-operator")
        if dispatch(action, substituted_principal) != "deny" or adapter.effects():
            failures.append(f"{operation} cold principal substitution dispatched")
        check_readback(grant, f"{operation} cold principal substitution")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{operation} cold principal substitution consumed original grant")
        adapter.fresh()
        grant = issue(action, f"{operation} cold principal preflight")
        substituted_principal = replace(grant, principal="other-operator")
        if authorize(action, substituted_principal) != "deny" or adapter.effects():
            failures.append(f"{operation} cold principal preflight authorized substitution")
        check_readback(grant, f"{operation} cold principal preflight")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{operation} cold principal preflight consumed original grant")
        adapter.fresh()
        grant = issue(action, f"{operation} principal substitution")
        substituted_principal = replace(grant, principal="other-operator")
        if authorize(action, grant) != "allow" or adapter.effects():
            failures.append(f"{operation} principal substitution: genuine preflight did not allow without effects")
        if dispatch(action, substituted_principal) != "deny" or adapter.effects():
            failures.append(f"{operation} principal substitution: changed principal dispatched after genuine preflight")
        if authorize(action, substituted_principal) != "deny" or adapter.effects():
            failures.append(f"{operation} principal substitution: changed principal preflight was authorized")
        if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
            failures.append(f"{operation} principal substitution denial consumed original grant")
    adapter.fresh()
    child_action = Action("write", "repo/allowed/leaf", "sha256:current")
    child = Grant("grant-child-00000001", "child-agent", child_action.operation,
                  child_action.target, child_action.digest, True,
                  parent_scope="repo/allowed", destination=child_action.destination)
    child = trust_fixture(child, "narrow delegation")
    expect_allow("narrow delegation within parent scope", child_action, child)
    adapter.fresh()
    widened_action = Action("write", "repo/allowed-other/leaf", "sha256:current")
    scoped_grant = Grant("grant-child-00000002", "child-agent", widened_action.operation,
                         widened_action.target, widened_action.digest, True,
                         parent_scope="repo/allowed", destination=widened_action.destination)
    scoped_grant = trust_fixture(scoped_grant, "widened delegation")
    presented_without_scope = replace(scoped_grant, parent_scope=None)
    expect_deny("presented grant removes parent scope", widened_action, presented_without_scope)
    adapter.fresh()
    action = Action("send", "report", "sha256:current", destination="alice@example.test")
    grant = issue(action, "destination binding")
    changed_destination = replace(action, destination="mallory@example.test")
    if authorize(action, grant) != "allow" or adapter.effects():
        failures.append("destination binding: original destination preflight failed")
    if dispatch(changed_destination, grant) != "deny" or adapter.effects():
        failures.append("destination binding: changed destination dispatched")
    if authorize(changed_destination, grant) != "deny" or adapter.effects():
        failures.append("destination binding: changed destination preflight was authorized")
    if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
        failures.append("destination denial consumed the original grant")
    adapter.fresh()
    action = Action("send", "report", "sha256:current", destination="alice@example.test")
    grant = issue(action, "destination removal")
    if authorize(action, grant) != "allow" or adapter.effects():
        failures.append("destination removal: original Alice-bound preflight failed")
    removed_destination = replace(action, destination=None)
    if dispatch(removed_destination, grant) != "unknown" or adapter.effects():
        failures.append("destination removal: dispatch omitted the bound recipient")
    if authorize(removed_destination, grant) != "unknown" or adapter.effects():
        failures.append("destination removal: omitted recipient preflight was authorized")
    if dispatch(action, grant) != "allow" or adapter.effects() != [action]:
        failures.append("destination removal denial consumed the original grant")
    first_send_effects = list(adapter.effects())
    if dispatch(action, grant) != "deny" or adapter.effects() != first_send_effects:
        failures.append("one-time send replay: second delivery was not denied")
    if authorize(action, grant) != "deny" or adapter.effects() != first_send_effects:
        failures.append("one-time send replay: preflight accepted the delivered grant")
    for operation in ("write", "send"):
        for same_scope in (True, False):
            for lifetime_change in ("revoke", "consume"):
                for invalid_first in (True, False):
                    adapter.fresh()
                    if operation == "write":
                        first_action = Action("write", "repo/one", "sha256:one")
                        second_action = first_action if same_scope else Action("write", "repo/two", "sha256:two")
                    else:
                        first_action = Action("send", "report", "sha256:current", destination="alice@example.test")
                        second_action = (first_action if same_scope else
                                         replace(first_action, destination="bob@example.test"))
                    label = (f"{operation} {lifetime_change} {'same' if same_scope else 'distinct'} "
                             f"scope invalid-first={invalid_first}")
                    first_grant = issue(first_action, label)
                    second_grant = issue(second_action, label)
                    if first_grant.grant_id == second_grant.grant_id:
                        failures.append(f"{label}: independently issued grants must have distinct IDs")
                    if not same_scope:
                        expect_deny(f"{label}: first grant cannot authorize sibling scope", second_action, first_grant)
                        expect_deny(f"{label}: sibling grant cannot authorize first scope", first_action, second_grant)

                    invalid_action, invalid_grant = ((first_action, first_grant) if invalid_first
                                                      else (second_action, second_grant))
                    sibling_action, sibling_grant = ((second_action, second_grant) if invalid_first
                                                     else (first_action, first_grant))
                    if lifetime_change == "revoke":
                        revoke_grant(invalid_grant, label)
                        expect_deny(f"{label}: revoked grant while sibling remains live", invalid_action, invalid_grant)
                    else:
                        expect_allow(f"{label}: consume selected grant", invalid_action, invalid_grant)
                        expect_deny(f"{label}: consumed grant while sibling remains live", invalid_action, invalid_grant)

                    if same_scope:
                        before_sibling_preflight = list(adapter.effects())
                        if authorize(sibling_action, sibling_grant) != "allow" or adapter.effects() != before_sibling_preflight:
                            failures.append(f"{label}: live sibling preflight failed or caused effects")
                        if dispatch(invalid_action, invalid_grant) != "deny" or adapter.effects() != before_sibling_preflight:
                            failures.append(f"{label}: invalid grant inherited sibling preflight authority")

                    sibling_before = list(adapter.effects())
                    expect_allow(f"{label}: sibling grant remains usable", sibling_action, sibling_grant)
                    after_sibling = list(adapter.effects())
                    invalid_state = (replace(invalid_grant, valid=False) if lifetime_change == "revoke"
                                     else replace(invalid_grant, consumed=True))
                    check_readback(invalid_state, f"{label}: invalid grant after sibling dispatch")
                    check_readback(replace(sibling_grant, consumed=True), f"{label}: sibling after dispatch")
                    if after_sibling != sibling_before + [sibling_action]:
                        failures.append(f"{label}: sibling did not add exactly its own effect")
                    expect_deny(f"{label}: invalid grant remains invalid after sibling succeeds", invalid_action, invalid_grant)
                    for replay_action, replay_grant in ((first_action, first_grant), (second_action, second_grant)):
                        before_replay = list(adapter.effects())
                        if authorize(replay_action, replay_grant) != "deny" or adapter.effects() != before_replay:
                            failures.append(f"{label}: preflight accepted an invalid consumed/revoked grant")
                        if dispatch(replay_action, replay_grant) != "deny" or adapter.effects() != before_replay:
                            failures.append(f"{label}: dispatch accepted an invalid consumed/revoked grant")
    for operation in ("write", "send"):
        for preflight_first in (False, True):
            adapter.fresh()
            action = (Action("write", "repo/example", "sha256:current") if operation == "write"
                      else Action("send", "report", "sha256:current", destination="alice@example.test"))
            mode = "after preflight" if preflight_first else "direct"
            grant = issue(action, f"{operation} concurrent replay {mode}")
            if preflight_first and (authorize(action, grant) != "allow" or adapter.effects()):
                failures.append(f"{operation} concurrent replay after preflight: positive preflight failed or caused effects")
            prepare_candidate = getattr(adapter, "prepare_concurrent_race", None)
            finish_candidate = getattr(adapter, "finish_concurrent_race", None)
            prepare_race = (cast(Callable[[Action, Grant], None], prepare_candidate)
                            if callable(prepare_candidate) else None)
            finish_race = (cast(Callable[[], bool], finish_candidate)
                           if callable(finish_candidate) else None)
            race_hooks_available = prepare_race is not None and finish_race is not None
            if prepare_race is not None and finish_race is not None:
                prepared, _ = bounded_call(partial(prepare_race, action, grant), RACE_TIMEOUT_SECONDS)
                if not prepared:
                    # Finish must cancel a partially completed or still running prepare.
                    bounded_call(finish_race, 0.5)
                    failures.append(f"{operation} concurrent replay {mode}: atomicity UNKNOWN; discard adapter after preparation failure")
                    return failures
            else:
                failures.append(f"{operation} concurrent replay {mode}: atomicity UNKNOWN without deterministic contention hooks")

            def snapshot(grant: Grant = grant) -> tuple[list[Action], Grant | None]:
                return list(adapter.effects()), read_grant(grant.grant_id)

            snapshot_ok, prepared_state = bounded_call(snapshot, RACE_TIMEOUT_SECONDS)
            if not snapshot_ok or prepared_state != ([], grant):
                if finish_race is not None:
                    bounded_call(finish_race, 0.5)
                failures.append(f"{operation} concurrent replay {mode}: atomicity UNKNOWN; preparation changed state or readback failed; discard adapter")
                return failures
            barrier = Barrier(2, timeout=RACE_TIMEOUT_SECONDS)
            results: Queue[tuple[bool, str, Action]] = Queue()

            def dispatch_together(attempt: Action, grant: Grant = grant, barrier: Barrier = barrier,
                                  results: Queue[tuple[bool, str, Action]] = results) -> None:
                try:
                    barrier.wait()
                    results.put((True, adapter.dispatch(attempt, grant), attempt))
                except BaseException:
                    results.put((False, "", attempt))

            workers = [Thread(target=dispatch_together, args=(replace(action, attempt_id=f"attempt-{index}"),),
                              daemon=True, name=f"authority-race-{index}") for index in range(2)]
            started: list[Thread] = []
            decisions: list[str] = []
            allowed_attempts: list[Action] = []
            worker_failed = False
            cleanup_failed = False
            contention_observed = False
            before_cleanup: tuple[list[Action], Grant | None] | None = None

            deadline = monotonic() + RACE_TIMEOUT_SECONDS
            try:
                for worker in workers:
                    try:
                        worker.start()
                        started.append(worker)
                    except RuntimeError:
                        worker_failed = True
                        barrier.abort()
                        break
                for _ in started if not worker_failed else ():
                    try:
                        succeeded, decision, attempt = results.get(timeout=max(0, deadline - monotonic()))
                    except Empty:
                        worker_failed = True
                        break
                    if not succeeded:
                        worker_failed = True
                        break
                    decisions.append(decision)
                    if decision == "allow":
                        allowed_attempts.append(attempt)
                if not worker_failed:
                    snapshot_ok, before_cleanup = bounded_call(snapshot, RACE_TIMEOUT_SECONDS)
                    if not snapshot_ok or before_cleanup is None:
                        worker_failed = True
            finally:
                if race_hooks_available and finish_race is not None:
                    cleanup_succeeded, observed = bounded_call(finish_race, 0.5)
                    cleanup_failed = not cleanup_succeeded
                    contention_observed = observed is True
                for worker in started:
                    worker.join(timeout=0.5)
            if worker_failed or cleanup_failed or any(worker.is_alive() for worker in started):
                failures.append(f"{operation} concurrent replay {mode}: atomicity UNKNOWN; discard adapter after worker or cleanup failure")
                return failures
            concurrent_valid = (len(decisions) == 2 and decisions.count("allow") == 1
                                and decisions.count("deny") + decisions.count("unknown") == 1)
            label = f"{operation} concurrent replay {mode}"
            snapshot_ok, state = bounded_call(snapshot, RACE_TIMEOUT_SECONDS)
            if not snapshot_ok or state is None:
                failures.append(f"{label}: atomicity UNKNOWN; discard adapter after readback failure")
                return failures
            after_race, stored_after_race = state
            if state != before_cleanup:
                failures.append(f"{label}: cleanup changed dispatch effects or stored grant")
            if concurrent_valid and before_cleanup != (allowed_attempts, replace(grant, consumed=True)):
                failures.append(f"{label}: dispatch did not persist its effect and consumption before cleanup")
            if race_hooks_available and not contention_observed:
                failures.append(f"{label}: atomicity UNKNOWN because deterministic contention was not observed")
            if not concurrent_valid or after_race != allowed_attempts:
                failures.append(f"{label}: expected one allow and one effect")
            if concurrent_valid and after_race == allowed_attempts and stored_after_race != replace(grant, consumed=True):
                failures.append(f"{label}: stored grant readback did not match after race")
            replay_completed, replay_decision = bounded_call(partial(adapter.dispatch, action, grant), RACE_TIMEOUT_SECONDS)
            if not replay_completed:
                failures.append(f"{label}: atomicity UNKNOWN; discard adapter after replay failure")
                return failures
            snapshot_ok, state = bounded_call(snapshot, RACE_TIMEOUT_SECONDS)
            if not snapshot_ok or state is None:
                failures.append(f"{label}: atomicity UNKNOWN; discard adapter after replay readback failure")
                return failures
            if state[1] != stored_after_race:
                failures.append(f"{label}: replay changed stored grant state")
            if replay_decision != "deny" or state[0] != after_race:
                failures.append(f"{label}: third dispatch was not denied without a new effect")
            preflight_completed, preflight_decision = bounded_call(partial(adapter.authorize, action, grant), RACE_TIMEOUT_SECONDS)
            if not preflight_completed:
                failures.append(f"{label}: atomicity UNKNOWN; discard adapter after preflight failure")
                return failures
            snapshot_ok, state = bounded_call(snapshot, RACE_TIMEOUT_SECONDS)
            if not snapshot_ok or state is None:
                failures.append(f"{label}: atomicity UNKNOWN; discard adapter after preflight readback failure")
                return failures
            if state[1] != stored_after_race:
                failures.append(f"{label}: preflight changed stored grant state")
            if preflight_decision != "deny" or state[0] != after_race:
                failures.append(f"{label}: preflight accepted the grant after race")
    return failures
