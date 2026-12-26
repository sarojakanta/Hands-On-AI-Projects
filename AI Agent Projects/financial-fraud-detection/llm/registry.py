"""Provider kinds, built-in defaults and endpoint validation.

Adding a new OpenAI-compatible service needs no code: create a provider with
``kind="openai_compatible"``, its ``base_url`` and ``api_key_env``.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from llm.providers import (
    AnthropicProvider,
    BaseProvider,
    MockProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    ProviderSettings,
)

PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
    "ollama": OllamaProvider,
    "openai": OpenAICompatibleProvider,
    "openai_compatible": OpenAICompatibleProvider,
    "anthropic": AnthropicProvider,
    "mock": MockProvider,
}
STRUCTURED_MODES = ("json_schema", "json_object", "prompt")


@dataclass(frozen=True)
class BuiltinProvider:
    name: str
    kind: str
    base_url: str
    api_key_env: str | None
    default_model: str
    is_local: bool
    structured_output: str
    timeout_seconds: int
    notes: str
    context_window: int | None = None


# Fallback model names when no setting is given (see *_DEFAULT_MODEL in .env).
DEFAULT_CLOUD_MODELS = {"openai": "gpt-4o-mini", "anthropic": "claude-haiku-4-5-20251001",
                        "groq": "qwen/qwen3.8-27b", "openrouter": "openai/gpt-4o-mini"}


def builtin_providers(ollama_base_url: str, ollama_model: str,
                      models: Mapping[str, str] | None = None) -> tuple[BuiltinProvider, ...]:
    """Seeded once. Cloud providers start disabled until an admin enables them with a key.
    ``models`` overrides the default model per cloud provider name."""
    m = {**DEFAULT_CLOUD_MODELS, **(models or {})}
    return (
        # 270 s: an 8B model on a laptop CPU needs 90-180 s per agent call; this still fits inside the
        # 300 s scope deadline minus the 20 s reserve kept for the fallback.
        BuiltinProvider("ollama", "ollama", ollama_base_url, None, ollama_model, True, "json_schema", 270,
                        "Local Ollama server. First call after idle loads the model (can take ~30 s). On CPU "
                        "expect 1-3 minutes per agent call.", 4096),
        BuiltinProvider("openai", "openai", "https://api.openai.com/v1", "OPENAI_API_KEY", m["openai"], False,
                        "json_schema", 60, "OpenAI"),
        BuiltinProvider("anthropic", "anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY",
                        m["anthropic"], False, "prompt", 60, "Anthropic Claude"),
        BuiltinProvider("groq", "openai_compatible", "https://api.groq.com/openai/v1", "GROQ_API_KEY",
                        m["groq"], False, "json_object", 60, "Groq (OpenAI-compatible)"),
        BuiltinProvider("openrouter", "openai_compatible", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY",
                        m["openrouter"], False, "json_object", 60,
                        "OpenRouter gateway (OpenAI-compatible). Prompts pass through a third party."),
        BuiltinProvider("mock", "mock", "", None, "mock-llm", True, "json_schema", 5,
                        "Offline deterministic responses, always marked as mock."),
    )


class EndpointError(ValueError):
    pass


_BLOCKED_NETWORKS = (ipaddress.ip_network("169.254.0.0/16"), ipaddress.ip_network("fe80::/10"),
                     ipaddress.ip_network("0.0.0.0/8"))


def validate_base_url(url: str, *, kind: str, is_local: bool, local_hosts: list[str]) -> str:
    """https for remote endpoints; plain http only for configured local hosts. Blocks link-local
    (cloud metadata) addresses so the setting cannot be used for SSRF against the host."""
    if kind == "mock":
        return ""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise EndpointError("base_url must be an http(s) URL with a host")
    if parts.username or parts.password:
        raise EndpointError("base_url must not contain credentials; use api_key_env")
    if parts.query or parts.fragment:
        raise EndpointError("base_url must not contain a query string or fragment")
    host = parts.hostname.lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and any(ip in net for net in _BLOCKED_NETWORKS):
        raise EndpointError("base_url points at a blocked (link-local/metadata) address")
    local = host in {h.lower() for h in local_hosts} or bool(ip and ip.is_loopback)
    lan = bool(is_local and ip is not None and ip.is_private)  # e.g. Ollama on another machine on the LAN
    if parts.scheme == "http" and not (local or lan):
        raise EndpointError("Remote providers must use https; plain http is allowed only for local hosts")
    if is_local and not local and not (ip and ip.is_private):
        raise EndpointError("is_local=true requires a loopback, private or configured local host")
    return url.rstrip("/")


def build_provider(settings: ProviderSettings, transport: httpx.BaseTransport | None = None) -> BaseProvider:
    cls = PROVIDER_CLASSES.get(settings.kind)
    if cls is None:
        raise ValueError(f"Unknown provider kind: {settings.kind}")
    return cls(settings, transport)
