"""LangChain/LangGraph bridge.

``ManagedChatModel`` is a LangChain ``BaseChatModel`` whose every call goes through
``LLMManager``, so LangGraph agents get the same routing, fallbacks, PII masking, limits and
logging as the rest of the platform. Agents must use this class instead of instantiating
provider-specific LangChain models directly.
"""

from __future__ import annotations

from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict

from llm.manager import LLMManager
from llm.types import ChatMessage, LLMRequest


class ManagedChatModel(BaseChatModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    manager: LLMManager
    scope: str = "default"
    max_tokens: int = 1024
    mask_terms: tuple[str, ...] = ()
    user_id: str | None = None

    @property
    def _llm_type(self) -> str:
        return "fraud-platform-managed"

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None,
                  run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any) -> ChatResult:
        system_parts: list[str] = []
        chat: list[ChatMessage] = []
        for message in messages:
            text = message.content if isinstance(message.content, str) else str(message.content)
            if isinstance(message, SystemMessage):
                system_parts.append(text)
            elif isinstance(message, AIMessage):
                chat.append(ChatMessage("assistant", text))
            elif isinstance(message, HumanMessage):
                chat.append(ChatMessage("user", text))
            else:  # tool or other message types are passed as user-visible data
                chat.append(ChatMessage("user", text))
        request = LLMRequest(messages=tuple(chat), system="\n\n".join(system_parts), max_tokens=self.max_tokens)
        result = self.manager.complete(request, scope=self.scope, mask_terms=self.mask_terms, user_id=self.user_id)
        r = result.response
        usage = {"input_tokens": r.input_tokens or 0, "output_tokens": r.output_tokens or 0,
                 "total_tokens": (r.input_tokens or 0) + (r.output_tokens or 0)}
        message = AIMessage(content=r.text, usage_metadata=usage, response_metadata={
            "provider": r.provider, "model": r.model, "is_mock": r.is_mock, "request_id": result.request_id,
            "used_fallback": result.used_fallback, "finish_reason": r.finish_reason})
        return ChatResult(generations=[ChatGeneration(message=message)])
