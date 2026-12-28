"""Tool definitions for agentic mode, built from the MCP servers' own input schemas.

An agent only sees the tools ``TOOL_POLICIES`` allows it, and never sees parameters the platform
fills in itself (``auth_token`` is minted per call by the MCP client; ``approval_id`` is set only when
a staff decision resumes a workflow). Schemas are simplified for small local models:
``anyOf [X, null]`` becomes ``X`` and titles are dropped.
"""
from typing import Any

from app.guardrails.tool_permissions import TOOL_POLICIES
from app.integrations.llm.base import ToolSpec

HIDDEN_ARGS = frozenset({"auth_token", "approval_id"})
_KEEP = ("type", "description", "enum", "minimum", "maximum", "minLength", "maxLength", "pattern", "items",
         "format", "default")


def _clean(prop: dict) -> dict:
    """One property schema, simplified."""
    if "anyOf" in prop:  # Optional[X] -> X
        options = [p for p in prop["anyOf"] if p.get("type") != "null"]
        merged = {**(options[0] if len(options) == 1 else {"type": "string"}),
                  **{k: v for k, v in prop.items() if k != "anyOf"}}
        return _clean(merged)
    out = {k: v for k, v in prop.items() if k in _KEEP}
    if "items" in out and isinstance(out["items"], dict):
        out["items"] = _clean(out["items"])
    if out.get("type") == "object" and "properties" in prop:
        out["properties"] = {k: _clean(v) for k, v in prop["properties"].items()}
    return out


def clean_schema(schema: dict | None) -> dict:
    """MCP input schema -> model-facing parameters (hidden arguments removed)."""
    schema = schema or {}
    props = {k: _clean(v) for k, v in (schema.get("properties") or {}).items() if k not in HIDDEN_ARGS}
    required = [r for r in schema.get("required") or [] if r in props]
    out: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    return out


def tool_specs_for(agent: str, mcp_tools: dict, include: set[str] | None = None,
                   exclude: set[str] | None = None, descriptions: dict[str, str] | None = None) -> list[ToolSpec]:
    """Tools ``agent`` may call (per ``TOOL_POLICIES``) that the MCP servers expose.

    ``include``/``exclude`` narrow the list further; ``descriptions`` overrides tool descriptions
    (e.g. clearer wording for a small model). Order follows ``TOOL_POLICIES``.
    """
    specs = []
    for name, policy in TOOL_POLICIES.items():
        if agent not in policy.agents or name not in mcp_tools:
            continue
        if (include is not None and name not in include) or (exclude and name in exclude):
            continue
        info = mcp_tools[name]
        text = (descriptions or {}).get(name) or (info.description or name).strip().split("\n\n")[0]
        specs.append(ToolSpec(name=name, description=text[:500], parameters=clean_schema(info.input_schema)))
    return specs


def sanitize_arguments(arguments: dict, spec: ToolSpec) -> dict:
    """Keep only declared, non-hidden arguments (the model cannot add auth_token, approval_id or extras)."""
    allowed = set(spec.parameters.get("properties", {}))
    return {k: v for k, v in (arguments or {}).items() if k in allowed and k not in HIDDEN_ARGS and v is not None}
