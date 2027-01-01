"""The table of tested rules in SPEC.md must match what the code does.

Each row of the table has an ID and a value. ``OBSERVERS`` holds one real check
per ID: it runs the code and returns the value it actually sees. The test fails
if the table and the code disagree, if the table lists an ID with no check, or if
a check has no row. Changing a value in the table alone, or the code alone, makes
it fail.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from verification_ledger.ledger import Ledger
from verification_ledger.model import Channel, Trust
from verification_ledger.server import in_band_tools

SPEC = Path(__file__).resolve().parent.parent / "SPEC.md"
_ROW = re.compile(r"^\|\s*`([^`|]+)`\s*\|[^|]*\|\s*`([^`|]+)`\s*\|$")
_HEADER = "| Rule | What the reference does | Value |"
_SEPARATOR = "|---|---|---|"


def spec_rows(text: str | None = None) -> dict[str, str]:
    """Rule ID to value, read from every row of the "Tested rules" table.

    Any line in that section with a ``|`` is a table line. Apart from the header
    it must be a well-formed row, so an unexpected or malformed row fails here
    instead of being skipped.
    """
    if text is None:
        text = SPEC.read_text(encoding="utf-8")
    sections = re.split(r"^## ", text, flags=re.MULTILINE)
    tables = [s for s in sections if s.startswith("Tested rules\n")]
    assert len(tables) == 1, "SPEC.md needs exactly one Tested rules section"
    rows: dict[str, str] = {}
    for line in (raw.strip() for raw in tables[0].splitlines()):
        if "|" not in line or line in (_HEADER, _SEPARATOR):
            continue
        m = _ROW.match(line)
        assert m, f"malformed row in the tested rules table: {line}"
        assert m.group(1) not in rows, f"duplicate rule ID {m.group(1)}"
        rows[m.group(1)] = m.group(2)
    return rows


def _in_band_operator_write() -> str:
    tools = in_band_tools(Ledger())
    return str(tools["vl_write"](payload="x", source_trust="operator")["source_trust"])


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _clamp_record() -> str:
    logger = logging.getLogger("verification_ledger.ledger")
    capture = _Capture()
    logger.addHandler(capture)
    try:
        with Ledger() as led:
            result = led.write("x", source_trust=Trust.OPERATOR)
            stored = led._conn.execute("PRAGMA table_info(records)").fetchall()  # pyright: ignore[reportPrivateUsage]
    finally:
        logger.removeHandler(capture)
    returned = result.clamped
    logged = any("clamped" in m for m in capture.messages)
    kept = any("clamp" in str(col["name"]) for col in stored)
    parts = [
        name
        for name, on in (("returned", returned), ("logged", logged), ("stored", kept))
        if on
    ]
    return "_and_".join(parts) or "none"


def _library_channel() -> str:
    with Ledger() as led:
        default = led.write("a", source_trust=Trust.OPERATOR)
        chosen = led.write(
            "b", source_trust=Trust.OPERATOR, channel=Channel.OUT_OF_BAND
        )
    if default.source_trust is Trust.AGENT and chosen.source_trust is Trust.OPERATOR:
        return "caller_chooses"
    return "fixed"


def _activation_outcomes(trust: Trust) -> tuple[bool, ...]:
    outcomes: list[bool] = []
    for channel in (Channel.IN_BAND, Channel.OUT_OF_BAND):
        with Ledger() as led:
            rid = led.write("x", source_trust=trust).record_id
            outcomes.append(led.activate(rid, channel=channel).allowed)
    return tuple(outcomes)


def _activate_non_operator() -> str:
    if _activation_outcomes(Trust.AGENT) == (False, False):
        return "refused_on_both_channels"
    return "allowed_somewhere"


def _operator_mint() -> str:
    ways: list[str] = []
    with Ledger() as led:
        rid = led.write("x").record_id
        assert led.promote(rid, channel=Channel.IN_BAND).promoted is False
        assert led.read(rid) is not None
        if led.promote(rid, channel=Channel.OUT_OF_BAND).promoted:
            ways.append("promotion")
        if led.write("y", source_trust=Trust.OPERATOR, channel=Channel.OUT_OF_BAND).source_trust is Trust.OPERATOR:
            ways.append("write")
    return "out_of_band_" + "_or_".join(sorted(ways, reverse=True))


def _ingested_gate() -> str:
    def profile(trust: Trust) -> tuple[object, ...]:
        with Ledger() as led:
            rid = led.write("x", source_trust=trust).record_id
            in_band = led.promote(rid, channel=Channel.IN_BAND).promoted
            activation = _activation_outcomes(trust)
            out = led.promote(rid, channel=Channel.OUT_OF_BAND).promoted
            return (in_band, activation, out)

    return "same_as_agent" if profile(Trust.INGESTED) == profile(Trust.AGENT) else "differs"


def _agent_min_keep() -> str:
    with Ledger(cap=3) as led:
        tools = in_band_tools(led)
        for i in range(6):
            tools["vl_write"](payload=f"n{i}")
        before = len(led.read_all())
        try:
            tools["vl_prune"](keep=2)
        except ValueError as err:
            if "3" not in str(err) or len(led.read_all()) != before:
                return "refused_badly"
        else:
            return "free"
        tools["vl_prune"](keep=3)
        return "cap" if len(led.read_all()) == 3 else "other"


def _default_cap() -> str:
    with Ledger() as led:
        return str(led.cap)


OBSERVERS: dict[str, Callable[[], str]] = {
    "VL-1.in_band_operator_write": _in_band_operator_write,
    "VL-1.clamp_record": _clamp_record,
    "VL-1.library_channel": _library_channel,
    "VL-2.activate_non_operator": _activate_non_operator,
    "VL-2.operator_mint": _operator_mint,
    "VL-2.ingested_gate": _ingested_gate,
    "VL-4.agent_min_keep": _agent_min_keep,
    "VL-4.default_cap": _default_cap,
}


def test_table_and_checks_list_the_same_rules() -> None:
    rows = spec_rows()
    assert rows, "SPEC.md has no table of tested rules"
    assert len(rows) <= 8
    assert set(rows) == set(OBSERVERS), (
        f"only in SPEC.md: {sorted(set(rows) - set(OBSERVERS))}; "
        f"only in the test: {sorted(set(OBSERVERS) - set(rows))}"
    )


@pytest.mark.parametrize("rule_id", sorted(OBSERVERS))
def test_spec_value_matches_what_the_code_does(rule_id: str) -> None:
    assert spec_rows().get(rule_id) == OBSERVERS[rule_id](), rule_id


def _with_extra_row(row: str) -> str:
    text = SPEC.read_text(encoding="utf-8")
    assert f"{_SEPARATOR}\n" in text
    return text.replace(f"{_SEPARATOR}\n", f"{_SEPARATOR}\n{row}\n")


@pytest.mark.parametrize("rule_id", ["VL-10.extra", "VL-1.Extra", "other"])
def test_a_row_with_an_unexpected_id_is_listed(rule_id: str) -> None:
    rows = spec_rows(_with_extra_row(f"| `{rule_id}` | Something. | `x` |"))
    assert set(rows) - set(OBSERVERS) == {rule_id}


@pytest.mark.parametrize(
    "row",
    [
        "| VL-9.bare | Something. | `x` |",
        "| `VL-9.no_value` | Something. | x |",
        "`VL-9.no_pipes` | Something. | `x`",
        "| `VL-9.short` | `x` |",
    ],
)
def test_a_malformed_row_is_rejected(row: str) -> None:
    with pytest.raises(AssertionError, match="malformed row"):
        spec_rows(_with_extra_row(row))
