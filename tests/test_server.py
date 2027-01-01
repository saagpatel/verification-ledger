"""The in-band MCP surface: it exposes no promotion tool and pins writes in-band."""

from __future__ import annotations

import pytest

from verification_ledger.ledger import Ledger
from verification_ledger.model import Channel, Trust
from verification_ledger.server import IN_BAND_TOOL_NAMES, build_server, in_band_tools


def test_surface_has_no_promotion_tool() -> None:
    tools = in_band_tools(Ledger())
    assert set(tools) == set(IN_BAND_TOOL_NAMES)
    # The structural VL-2 guarantee: nothing on the in-band surface can promote.
    assert not any("promote" in name for name in tools)


def test_write_tool_clamps_in_band_operator() -> None:
    tools = in_band_tools(Ledger())
    result = tools["vl_write"](payload="x", source_trust="operator")
    assert result["clamped"] is True
    assert result["source_trust"] == "agent"


def test_read_tool_carries_the_envelope() -> None:
    tools = in_band_tools(Ledger())
    rid = tools["vl_write"](payload="x", source_trust="agent")["record_id"]
    record = tools["vl_read"](record_id=rid)
    assert record is not None
    assert record["instruction_boundary"]["kind"] == "stored_data_not_instructions"
    assert record["instruction_boundary"]["source_trust"] == "agent"


def test_activate_tool_refuses_agent_in_band() -> None:
    tools = in_band_tools(Ledger())
    rid = tools["vl_write"](payload="x", source_trust="agent")["record_id"]
    result = tools["vl_activate"](record_id=rid)
    assert result["allowed"] is False
    assert result["actionable"] is False


def test_prune_and_health_tools() -> None:
    tools = in_band_tools(Ledger(cap=1))
    tools["vl_write"](payload="keep", source_trust="agent", durable=True)
    for i in range(4):
        tools["vl_write"](payload=f"n{i}", source_trust="agent")
    pruned = tools["vl_prune"](keep=1)
    assert pruned["pruned_count"] == 3
    health = tools["vl_health"]()
    assert health["ok"] is True
    assert health["durable_protected"] == 1


def test_prune_tool_never_goes_below_the_cap_the_starter_set() -> None:
    led = Ledger(cap=3)
    tools = in_band_tools(led)
    for i in range(6):
        tools["vl_write"](payload=f"n{i}")
    for keep in (0, 1, 2, -1):
        with pytest.raises(ValueError, match="cap of 3"):
            tools["vl_prune"](keep=keep)
        assert len(led.read_all()) == 6  # a refusal removes nothing
    assert tools["vl_prune"]()["pruned_count"] == 3  # no number: clean to the cap
    assert tools["vl_prune"](keep=3)["pruned_count"] == 0
    assert len(led.read_all()) == 3


def test_python_prune_stays_free() -> None:
    led = Ledger(cap=3)
    for i in range(4):
        led.write(f"n{i}")
    assert led.prune(keep=0).pruned_count == 4


def test_cap_cannot_be_negative() -> None:
    with pytest.raises(ValueError):
        Ledger(cap=-1)


def test_serve_keep_flag_sets_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from verification_ledger import server

    seen: list[int] = []

    class _Stub:
        def run(self) -> None:
            return None

    def fake_build(ledger: Ledger, name: str = "x") -> _Stub:
        seen.append(ledger.cap)
        return _Stub()

    monkeypatch.setattr(server, "build_server", fake_build)
    assert server.main([":memory:", "--keep", "7"]) == 0
    assert server.main([":memory:"]) == 0
    assert seen == [7, 1000]


def test_build_server_registers_the_in_band_tools() -> None:
    mcp = pytest.importorskip("mcp")  # requires the mcp extra (present in dev)
    assert mcp is not None
    server = build_server(Ledger(), name="test-ledger")
    # A FastMCP server was constructed and the tools registered without error.
    assert server is not None


def test_new_agent_notes_cannot_push_out_an_operator_note() -> None:
    with Ledger(cap=3) as led:
        tools = in_band_tools(led)
        promoted = tools["vl_write"](payload="standing order")["record_id"]
        led.promote(promoted, channel=Channel.OUT_OF_BAND)
        written = led.write(
            "direct order", source_trust=Trust.OPERATOR, channel=Channel.OUT_OF_BAND
        ).record_id
        newest = [tools["vl_write"](payload=f"n{i}")["record_id"] for i in range(6)]
        tools["vl_prune"]()
        assert [r.record.id for r in led.read_all()] == [promoted, written, *newest[3:]]
        # Nor can a library call with no room at all.
        led.prune(keep=0)
        assert [r.record.id for r in led.read_all()] == [promoted, written]
