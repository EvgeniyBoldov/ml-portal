from __future__ import annotations

import pytest

from app.agents.mcp_discovery import MCPDiscoveryValidationError, parse_discovered_operation


def test_discovery_defaults_when_x_runtime_missing() -> None:
    discovered = parse_discovered_operation(
        tool_name="netbox.get_device",
        description="Get device",
        input_schema={"type": "object"},
        output_schema=None,
    )
    assert discovered.risk_level == "safe"
    assert discovered.side_effects is False
    assert discovered.requires_confirmation is False
    assert discovered.credential_scope == "auto"
    assert discovered.input_schema["x-runtime"] == {
        "risk_level": "safe",
        "side_effects": False,
        "requires_confirmation": False,
        "credential_scope": "auto",
    }


def test_discovery_merges_partial_x_runtime_with_defaults() -> None:
    discovered = parse_discovered_operation(
        tool_name="jira.search",
        description="Search issues",
        input_schema={
            "type": "object",
            "x-runtime": {
                "risk_level": "write",
            },
        },
        output_schema=None,
    )
    assert discovered.risk_level == "write"
    assert discovered.side_effects is False
    assert discovered.requires_confirmation is False
    assert discovered.credential_scope == "auto"


def test_unknown_risk_level_is_preserved_as_reported_and_runs_restrictively() -> None:
    discovered = parse_discovered_operation(
        tool_name="jira.delete",
        description="Delete issue",
        input_schema={"type": "object", "x-runtime": {"risk_level": "banana"}},
        output_schema=None,
    )
    assert discovered.reported_risk_level == "banana"
    assert discovered.risk_level == "destructive"


def test_discovery_rejects_invalid_credential_scope() -> None:
    with pytest.raises(MCPDiscoveryValidationError, match="invalid x-runtime.credential_scope"):
        parse_discovered_operation(
            tool_name="jira.search",
            description="Search issue",
            input_schema={
                "type": "object",
                "x-runtime": {"credential_scope": "invalid"},
            },
            output_schema=None,
        )


# ── External MCP servers (trust_runtime_metadata=False): annotation fallback ──


def test_external_destructive_hint_survives_as_reported_risk() -> None:
    discovered = parse_discovered_operation(
        tool_name="dcplaner.discard_timeslot",
        description="Отменяет тайм-слот",
        input_schema={"type": "object"},
        output_schema=None,
        annotations={"destructiveHint": True, "readOnlyHint": False},
        trust_runtime_metadata=False,
    )
    assert discovered.reported_risk_level == "destructive"
    # Runtime flags stay at safe defaults: the platform resolves
    # confirmation policy from the stored binary risk, not from the server.
    assert discovered.risk_level == "safe"
    assert discovered.requires_confirmation is False
    assert "x-runtime" not in discovered.input_schema


def test_external_read_only_hint_survives_as_reported_risk() -> None:
    discovered = parse_discovered_operation(
        tool_name="dcplaner.search_job_cards",
        description="Ищет карточки работ",
        input_schema={"type": "object"},
        output_schema=None,
        annotations={"destructiveHint": False, "readOnlyHint": True},
        trust_runtime_metadata=False,
    )
    assert discovered.reported_risk_level == "read_only"


def test_external_explicit_x_runtime_wins_over_annotations() -> None:
    discovered = parse_discovered_operation(
        tool_name="dcplaner.discard_timeslot",
        description="Отменяет тайм-слот",
        input_schema={"type": "object", "x-runtime": {"risk_level": "risky"}},
        output_schema=None,
        annotations={"readOnlyHint": True},
        trust_runtime_metadata=False,
    )
    assert discovered.reported_risk_level == "risky"
    assert discovered.input_schema["x-runtime"] == {"risk_level": "risky"}


def test_external_invalid_x_runtime_falls_back_to_annotations() -> None:
    discovered = parse_discovered_operation(
        tool_name="dcplaner.discard_timeslot",
        description="Отменяет тайм-слот",
        input_schema={"type": "object", "x-runtime": {"risk_level": "write"}},
        output_schema=None,
        annotations={"destructiveHint": True},
        trust_runtime_metadata=False,
    )
    assert discovered.reported_risk_level == "destructive"


def test_external_without_hints_stays_unclassified() -> None:
    discovered = parse_discovered_operation(
        tool_name="dcplaner.unknown_tool",
        description="Неизвестный тулз",
        input_schema={"type": "object"},
        output_schema=None,
        trust_runtime_metadata=False,
    )
    assert discovered.reported_risk_level is None


def test_external_non_true_hints_stay_unclassified() -> None:
    # Both hints present but neither is True (e.g. explicit False/False) —
    # no classification signal, the tool stays unclassified by design.
    discovered = parse_discovered_operation(
        tool_name="dcplaner.ambiguous_tool",
        description="Амбивалентный тулз",
        input_schema={"type": "object"},
        output_schema=None,
        annotations={"destructiveHint": False, "readOnlyHint": False},
        trust_runtime_metadata=False,
    )
    assert discovered.reported_risk_level is None
