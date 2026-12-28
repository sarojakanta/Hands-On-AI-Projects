"""LLM manager: provider selection, fallback chain and privacy guard.

Agents depend only on :class:`LLMManager`, never on a concrete provider, so
switching between Ollama, Groq, Claude, OpenAI or OpenRouter is a configuration change.
"""
import json
import re
from dataclasses import replace

import httpx

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.integrations.llm.base import LLMError, LLMMessage, LLMNotConfigured, LLMProvider, LLMResponse, ToolSpec
from app.integrations.llm.providers import DEFAULT_BASE_URLS, PROVIDER_REGISTRY, MockProvider

log = get_logger(__name__)


def default_model(name: str, settings: Settings) -> str:
    """Model for provider ``name``: LLM_MODEL for the primary provider, else <PROVIDER>_DEFAULT_MODEL."""
    if name == settings.llm_provider.strip().lower() and settings.llm_model:
        return settings.llm_model
    return getattr(settings, f"{name}_default_model")


def build_provider(name: str, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> LLMProvider:
    """Instantiate provider ``name`` from settings."""
    name = name.strip().lower()
    if name not in PROVIDER_REGISTRY:
        raise LLMNotConfigured(f"Unknown LLM provider '{name}'. Choose from {sorted(PROVIDER_REGISTRY)}")
    if name == "mock":
        return MockProvider()
    model = default_model(name, settings)
    keys = {
        "openai": settings.openai_api_key,
        "anthropic": settings.anthropic_api_key,
        "groq": settings.groq_api_key,
        "openrouter": settings.openrouter_api_key,
    }
    key = keys[name].get_secret_value() if name in keys else ""
    base = settings.ollama_base_url if name == "ollama" else DEFAULT_BASE_URLS[name]
    provider = PROVIDER_REGISTRY[name](
        model, settings.llm_timeout_seconds, settings.llm_temperature,
        base_url=base, api_key=key, transport=transport,
    )
    if name == "ollama" and settings.ollama_keep_alive:
        provider.keep_alive = settings.ollama_keep_alive
    return provider


class LLMManager:
    """Facade used by agents.

    * Tries the primary provider, then each fallback.
    * Masks PII in prompts before they leave the machine (external providers only).
    * Refuses external providers when ``LLM_ALLOW_EXTERNAL=false``.
    """

    def __init__(self, providers: list[LLMProvider], allow_external: bool = True, masker=None,
                 max_input_chars: int = 24000, max_output_tokens: int = 2048):
        if not providers:
            raise ValueError("At least one LLM provider is required")
        self.providers = providers
        self.allow_external = allow_external
        self._masker = masker
        self.max_input_chars = max_input_chars
        self.max_output_tokens = max_output_tokens

    @classmethod
    def from_settings(cls, settings: Settings | None = None, masker=None) -> "LLMManager":
        s = settings or get_settings()
        names = [s.llm_provider] + [n for n in s.llm_fallback_providers.split(",") if n.strip()]
        providers: list[LLMProvider] = []
        for n in names:
            try:
                providers.append(build_provider(n, s))
            except LLMNotConfigured as exc:
                log.warning("LLM provider skipped: %s", exc)
        if not providers:
            log.warning("No usable LLM provider configured; falling back to mock provider")
            providers = [MockProvider()]
        return cls(providers, allow_external=s.llm_allow_external, masker=masker,
                   max_input_chars=s.llm_max_input_chars, max_output_tokens=s.llm_max_output_tokens)

    @property
    def primary(self) -> LLMProvider:
        return self.providers[0]

    @property
    def is_mock(self) -> bool:
        return all(isinstance(p, MockProvider) for p in self.providers)

    async def warm(self, timeout: float = 180.0) -> bool:
        """Load the primary provider's model (local providers only; hosted ones need nothing)."""
        p = self.primary
        if isinstance(p, MockProvider) or (p.external and not self.allow_external):
            return True
        return await p.warm(timeout)

    @property
    def identity(self) -> str:
        """Stable id of the provider chain (used as part of answer-cache keys)."""
        return ",".join(f"{p.name}:{p.model}" for p in self.providers)

    def _fit_budget(self, messages: list[LLMMessage]) -> list[LLMMessage]:
        """Enforce LLM_MAX_INPUT_CHARS.

        System messages are always kept. Older non-system messages are dropped first; if the
        newest message alone is still too large, it is truncated from the start (keeping its end).
        """
        budget = self.max_input_chars
        system = [m for m in messages if m.role == "system"]
        others = [m for m in messages if m.role != "system"]
        remaining = budget - sum(len(m.content) for m in system)
        kept: list[LLMMessage] = []
        for m in reversed(others):
            if len(m.content) <= remaining:
                kept.append(m)
                remaining -= len(m.content)
            elif not kept and remaining > 0:
                kept.append(replace(m, content=m.content[-remaining:]))
                remaining = 0
            else:
                break
        if len(kept) < len(others):
            log.info("LLM prompt trimmed to %d chars (dropped %d messages)", budget, len(others) - len(kept))
        kept.reverse()
        while kept and kept[0].role == "tool":  # a tool result whose call was trimmed away is invalid
            kept.pop(0)
        return system + kept

    def _prepare(self, provider: LLMProvider, messages: list[LLMMessage]) -> list[LLMMessage]:
        if provider.external and self._masker is not None:
            messages = [replace(m, content=self._masker(m.content)) for m in messages]
        return self._fit_budget(messages)

    @property
    def supports_tools(self) -> bool:
        """True when at least one usable provider can call tools (agentic mode needs this)."""
        return any(p.supports_tools and (self.allow_external or not p.external) for p in self.providers)

    async def complete_tools(self, messages: list[LLMMessage], tools: list[ToolSpec],
                             max_tokens: int = 600, timeout: float | None = None) -> LLMResponse | None:
        """Tool-calling completion through the provider chain; ``None`` if no provider could answer."""
        max_tokens = max(1, min(max_tokens, self.max_output_tokens))
        for provider in self.providers:
            if not provider.supports_tools:
                continue
            if provider.external and not self.allow_external:
                log.info("Skipping external provider %s (LLM_ALLOW_EXTERNAL=false)", provider.name)
                continue
            try:
                return await provider.complete_tools(self._prepare(provider, messages), tools, max_tokens, timeout)
            except LLMError as exc:
                log.warning("LLM provider %s (tools) failed: %s", provider.name, exc)
        return None

    async def complete(self, messages: list[LLMMessage], json_mode: bool = False,
                       max_tokens: int = 600) -> LLMResponse | None:
        """Return a completion, or ``None`` if every provider failed (callers must degrade gracefully)."""
        max_tokens = max(1, min(max_tokens, self.max_output_tokens))
        for provider in self.providers:
            if provider.external and not self.allow_external:
                log.info("Skipping external provider %s (LLM_ALLOW_EXTERNAL=false)", provider.name)
                continue
            try:
                resp = await provider.complete(self._prepare(provider, messages), json_mode, max_tokens)
                if resp.text or isinstance(provider, MockProvider):
                    return resp
            except LLMError as exc:
                log.warning("LLM provider %s failed: %s", provider.name, exc)
        return None

    async def complete_json(self, messages: list[LLMMessage], max_tokens: int = 300) -> dict | None:
        """Completion parsed as a JSON object; ``None`` on failure or malformed output."""
        resp = await self.complete(messages, json_mode=True, max_tokens=max_tokens)
        if not resp or not resp.text:
            return None
        match = re.search(r"\{.*\}", resp.text, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
