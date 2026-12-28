"""Provider-neutral LLM types."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class LLMError(Exception):
    """Raised when a provider call fails. Messages never contain secrets."""


class LLMNotConfigured(LLMError):
    """The provider is selected but its credentials / endpoint are missing."""


@dataclass(frozen=True)
class ToolSpec:
    """A tool the model may call: name, description and a JSON-schema object for its arguments."""

    name: str
    description: str
    parameters: dict


@dataclass(frozen=True)
class ToolCall:
    """One tool call requested by the model."""

    id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class LLMMessage:
    role: str  # system | user | assistant | tool
    content: str
    tool_calls: tuple[ToolCall, ...] = ()  # assistant: the calls it made
    tool_call_id: str = ""  # tool: which call this result answers
    name: str = ""  # tool: the tool's name


@dataclass
class LLMResponse:
    text: str
    provider: str
    model: str
    usage: dict = field(default_factory=dict)
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMProvider(ABC):
    """One concrete backend (Ollama, OpenAI, ...)."""

    name: str = "base"
    #: True when prompts leave the machine. Triggers PII masking in :class:`LLMManager`.
    external: bool = True

    def __init__(self, model: str, timeout: float, temperature: float):
        self.model = model
        self.timeout = timeout
        self.temperature = temperature

    #: True when the provider implements :meth:`complete_tools` (function calling).
    supports_tools: bool = False

    @abstractmethod
    async def complete(self, messages: list[LLMMessage], json_mode: bool = False,
                       max_tokens: int = 600) -> LLMResponse:
        """Return the model completion for ``messages``."""

    async def complete_tools(self, messages: list[LLMMessage], tools: list[ToolSpec],
                             max_tokens: int = 600, timeout: float | None = None) -> LLMResponse:
        """Completion that may request tool calls (``LLMResponse.tool_calls``) instead of, or with, text."""
        raise LLMNotConfigured(f"{self.name}: tool calling is not supported")

    async def warm(self, timeout: float = 180.0) -> bool:
        """Load the model so the next request is fast. Hosted providers have nothing to load."""
        return True
