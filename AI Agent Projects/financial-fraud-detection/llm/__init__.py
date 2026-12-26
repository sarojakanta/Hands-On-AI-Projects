"""Provider-neutral LLM layer: adapters (Ollama, OpenAI, Anthropic, any OpenAI-compatible API,
mock), the LLMManager with fallbacks/retries/limits, PII masking, guardrails and a LangChain bridge.

LLM output is advisory only. It never determines a fraud score or performs an action."""
