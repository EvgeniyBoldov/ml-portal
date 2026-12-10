from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional

try:
    import jsonschema
    _JSONSCHEMA_AVAILABLE = True
except ImportError:
    _JSONSCHEMA_AVAILABLE = False


RuntimeRiskLevel = Literal["safe", "write", "destructive"]
RuntimeCredentialScope = Literal["platform", "user", "auto"]

DEFAULT_RISK_LEVEL: RuntimeRiskLevel = "safe"
DEFAULT_SIDE_EFFECTS = False
DEFAULT_REQUIRES_CONFIRMATION = False
DEFAULT_CREDENTIAL_SCOPE: RuntimeCredentialScope = "auto"


class MCPDiscoveryValidationError(ValueError):
    """Raised when MCP-discovered operation metadata is invalid."""


@dataclass(slots=True, frozen=True)
class DiscoveredOperation:
    name: str
    description: str
    input_schema: Dict[str, Any]
    output_schema: Optional[Dict[str, Any]]
    risk_level: RuntimeRiskLevel
    side_effects: bool
    requires_confirmation: bool
    credential_scope: RuntimeCredentialScope
    reported_risk_level: Optional[str]


def _validate_json_schema_structure(tool_name: str, schema: Dict[str, Any]) -> None:
    """Raise MCPDiscoveryValidationError if schema is not a valid JSON Schema."""
    if not _JSONSCHEMA_AVAILABLE:
        return
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.exceptions.SchemaError as exc:
        raise MCPDiscoveryValidationError(
            f"MCP discovery error for tool '{tool_name}': invalid inputSchema — {exc.message}"
        ) from exc


def parse_discovered_operation(
    *,
    tool_name: str,
    description: Optional[str],
    input_schema: Optional[Dict[str, Any]],
    output_schema: Optional[Dict[str, Any]],
    annotations: Optional[Dict[str, Any]] = None,
    trust_runtime_metadata: bool = True,
) -> DiscoveredOperation:
    normalized_input_schema = dict(input_schema or {})
    _validate_json_schema_structure(tool_name, normalized_input_schema)
    runtime_payload = normalized_input_schema.get("x-runtime")
    reported_risk_level = None
    if trust_runtime_metadata and isinstance(runtime_payload, dict) and runtime_payload.get("risk_level") is not None:
        reported_risk_level = str(runtime_payload["risk_level"]).strip() or None
    elif isinstance(annotations, dict):
        # MCP's standard annotations are boolean hints rather than a risk
        # taxonomy. Preserve the useful hints as readable catalog labels.
        if annotations.get("destructiveHint") is True:
            reported_risk_level = "destructive"
        elif annotations.get("readOnlyHint") is True:
            reported_risk_level = "read_only"
    if trust_runtime_metadata:
        runtime_flags = _parse_runtime_flags(
            tool_name=tool_name,
            runtime_payload=runtime_payload,
        )
    else:
        # An external MCP server may describe capabilities, but it cannot
        # select credential ownership or platform policy. Only the binary
        # risk classification survives discovery — either an explicit
        # x-runtime risk_level or MCP standard annotation hints, which the
        # catalog normalizes to safe/risky. Runtime authorization is
        # resolved from the platform's per-operation policy later.
        risk_level = str(
            runtime_payload.get("risk_level") or ""
            if isinstance(runtime_payload, dict) else ""
        ).strip().lower()
        trusted_risk = risk_level if risk_level in {"safe", "risky"} else None
        normalized_input_schema.pop("x-runtime", None)
        if trusted_risk is not None:
            normalized_input_schema["x-runtime"] = {"risk_level": trusted_risk}
        runtime_flags = RuntimeFlags(
            risk_level="safe",
            side_effects=False,
            requires_confirmation=False,
            credential_scope="auto",
        )
        # Priority: explicit x-runtime risk_level > annotation hints >
        # unclassified. Annotation-derived labels ("destructive"/"read_only")
        # are normalized to the binary enum by the discovery catalog.
        if trusted_risk is not None:
            reported_risk_level = trusted_risk
    if trust_runtime_metadata:
        normalized_input_schema["x-runtime"] = {
            "risk_level": runtime_flags.risk_level,
            "side_effects": runtime_flags.side_effects,
            "requires_confirmation": runtime_flags.requires_confirmation,
            "credential_scope": runtime_flags.credential_scope,
        }
    return DiscoveredOperation(
        name=tool_name,
        description=str(description or ""),
        input_schema=normalized_input_schema,
        output_schema=output_schema if isinstance(output_schema, dict) else None,
        risk_level=runtime_flags.risk_level,
        side_effects=runtime_flags.side_effects,
        requires_confirmation=runtime_flags.requires_confirmation,
        credential_scope=runtime_flags.credential_scope,
        reported_risk_level=reported_risk_level,
    )


@dataclass(slots=True, frozen=True)
class RuntimeFlags:
    risk_level: RuntimeRiskLevel = DEFAULT_RISK_LEVEL
    side_effects: bool = DEFAULT_SIDE_EFFECTS
    requires_confirmation: bool = DEFAULT_REQUIRES_CONFIRMATION
    credential_scope: RuntimeCredentialScope = DEFAULT_CREDENTIAL_SCOPE


def _parse_runtime_flags(*, tool_name: str, runtime_payload: Any) -> RuntimeFlags:
    if runtime_payload is None:
        return RuntimeFlags()
    if not isinstance(runtime_payload, dict):
        raise MCPDiscoveryValidationError(
            f"MCP discovery error for tool '{tool_name}' operation '{tool_name}': "
            "x-runtime must be an object"
        )

    risk_level_raw = runtime_payload.get("risk_level", DEFAULT_RISK_LEVEL)
    risk_level = str(risk_level_raw or "").strip().lower()
    # Preserve provider-specific labels separately for the admin catalog.
    # Until those labels have explicit mappings, unknown values use the most
    # restrictive runtime behavior (USER_ONLY credentials via destructive).
    if risk_level not in {"safe", "write", "destructive"}:
        risk_level = "destructive"

    side_effects_raw = runtime_payload.get("side_effects", DEFAULT_SIDE_EFFECTS)
    if not isinstance(side_effects_raw, bool):
        raise MCPDiscoveryValidationError(
            f"MCP discovery error for tool '{tool_name}' operation '{tool_name}': "
            "x-runtime.side_effects must be boolean"
        )

    requires_confirmation_raw = runtime_payload.get(
        "requires_confirmation",
        DEFAULT_REQUIRES_CONFIRMATION,
    )
    if not isinstance(requires_confirmation_raw, bool):
        raise MCPDiscoveryValidationError(
            f"MCP discovery error for tool '{tool_name}' operation '{tool_name}': "
            "x-runtime.requires_confirmation must be boolean"
        )

    credential_scope_raw = runtime_payload.get(
        "credential_scope",
        DEFAULT_CREDENTIAL_SCOPE,
    )
    credential_scope = str(credential_scope_raw or "").strip().lower()
    if credential_scope not in {"platform", "user", "auto"}:
        raise MCPDiscoveryValidationError(
            f"MCP discovery error for tool '{tool_name}' operation '{tool_name}': "
            f"invalid x-runtime.credential_scope='{credential_scope_raw}'"
        )

    return RuntimeFlags(
        risk_level=risk_level,  # type: ignore[arg-type]
        side_effects=side_effects_raw,
        requires_confirmation=requires_confirmation_raw,
        credential_scope=credential_scope,  # type: ignore[arg-type]
    )
