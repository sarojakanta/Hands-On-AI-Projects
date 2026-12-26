# LLM Integration (Phase 4)

One provider-neutral `LLMManager` handles every LLM call. Providers and models are stored in the
database and edited in the dashboard (**LLM Settings**, ADMIN) or through `/api/v1/llm`. A
change applies on the **next call**, with no restart.

LLM output is advisory. It never sets a fraud score (Phase 3 scoring uses no LLM) and never
performs an action (sensitive tools go through the Policy Enforcement Engine and human approval).

## Architecture

```mermaid
flowchart LR
    A[Agent / service / playground] --> M[LLMManager]
    M --> C[(llm_providers<br/>model_configurations)]
    M --> S[SecretResolver<br/>env / .env by name]
    M --> G[Guardrails<br/>limits · injection scan]
    M --> PII[PII masker<br/>non-local only]
    M --> CB[Circuit breaker<br/>per provider/model]
    M --> P1[Ollama]
    M --> P2[OpenAI]
    M --> P3[Anthropic]
    M --> P4[OpenAI-compatible<br/>Groq · OpenRouter · Together · vLLM · LM Studio ...]
    M --> P5[Mock]
    M --> L[(llm_call_logs<br/>metadata only)]
    LC[LangChain ManagedChatModel] --> M
```

| Module | Responsibility |
|---|---|
| `llm/types.py` | Request/response types and errors (`timeout`, `unavailable`, `rate_limited`, `auth`, `bad_request`, `bad_response`, ...) |
| `llm/providers/` | Adapters over plain HTTP (`httpx`): `ollama`, `openai_compatible` (used for `openai` too), `anthropic`, `mock` |
| `llm/registry.py` | Built-in provider defaults, kind-to-adapter mapping, base-URL validation |
| `llm/manager.py` | Routing, fallbacks, retries, deadline, circuit breaker, masking, structured output, logging |
| `llm/pii.py` · `llm/guardrails.py` | Reversible PII masking; injection detection, untrusted-data wrapping, output redaction |
| `llm/secrets.py` | Reads API keys by environment-variable name |
| `llm/langchain_adapter.py` | `ManagedChatModel`: a LangChain `BaseChatModel` that routes through the manager (used by LangGraph agents in Phase 6) |
| `services/llm_service.py` | Database-backed config, seeding, call logs, admin operations |

**Why no OpenRouter-only design:** OpenRouter cannot reach a local Ollama, it adds a third party
that sees banking prompts, and it charges a fee on credits. It is available as one optional provider.

## Providers

Seeded on `init-db`:

| Name | Kind | Starts | Key variable | Default model |
|---|---|---|---|---|
| ollama | ollama (local) | **enabled** | none | `llama3.1:latest` |
| mock | mock | **enabled** | none | `mock-llm` |
| openai | openai | disabled | `OPENAI_API_KEY` | `gpt-4o-mini` |
| anthropic | anthropic | disabled | `ANTHROPIC_API_KEY` | `claude-3-5-haiku-latest` |
| groq | openai_compatible | disabled | `GROQ_API_KEY` | `llama-3.1-8b-instant` |
| openrouter | openai_compatible | disabled | `OPENROUTER_API_KEY` | `openai/gpt-4o-mini` |

**Default route:** `ollama / llama3.1:latest`, then `mock / mock-llm`, with a 300 s deadline per call.

**Adding a provider** needs no code if it speaks the OpenAI Chat Completions API (Together,
Mistral, DeepSeek, Fireworks, vLLM, LM Studio and others). Create it in LLM Settings, or call
`POST /api/v1/llm/providers` with:

- `kind: "openai_compatible"`;
- its `base_url`;
- `api_key_env` (for example `TOGETHER_API_KEY`);
- a default model.

A provider with a different API needs one adapter class in `llm/providers/`, registered in `PROVIDER_CLASSES`.

### Using a cloud model (for example Claude)

1. Add the key to `.env`, for example `ANTHROPIC_API_KEY=...`. It is read on every call, so no restart is needed.
2. In LLM Settings → Providers, select `anthropic`, tick **Enabled**, and click **Test connection**.
3. In **Models per agent**, choose which scope uses it. For example, keep `default` on Ollama and
   set `reporting` to `anthropic / claude-...` with a fallback to `ollama:llama3.1:latest`.

## Scopes (per-agent models)

A scope is `default` or an agent name: `supervisor`, `transaction_analysis`, `customer_behaviour`,
`fraud_risk`, `investigation`, `compliance`, `reporting` or `knowledge_graph`. Each scope sets:

- the primary provider and model;
- up to 5 ordered fallbacks;
- temperature;
- the maximum output tokens;
- the **deadline** (`timeout_seconds`) for the whole call, including all retries and fallbacks;
- `max_retries` per target.

A scope with no row of its own, or a disabled one, uses `default`.

## Call pipeline

For every call the manager:

1. **Loads a fresh snapshot** of providers and scopes. This is a small database read, and it is what
   makes edits apply immediately and consistently across API processes.
2. **Checks input size** against `LLM_MAX_INPUT_CHARS` before any network call, and caps output at
   min(request, scope, `LLM_MAX_OUTPUT_TOKENS`).
3. **Scans user content** for injection phrases and records the flags. The call is not blocked;
   callers decide what to do with the flags.
4. **Walks the chain.** A target is skipped when:
   - the provider is disabled or unknown;
   - its key is missing;
   - its circuit is open;
   - it is the mock provider in production.
5. **Masks PII** for providers with `mask_pii` (required for every non-local provider):
   - emails, card numbers (full or partly masked), IBANs, account numbers, phone numbers and IP addresses;
   - names the caller supplies.

   Placeholders such as `[EMAIL_1]` are restored in the answer.
6. **Calls the adapter** with a per-request timeout of min(provider timeout, time left before the deadline).
   - Ollama is sent `think: false`, so reasoning models such as qwen3 and deepseek-r1 answer instead
     of spending the token budget on hidden reasoning.
   - Any `<think>…</think>` block is removed from every provider's output.
7. **Handles errors:**

   | Error | What happens |
   |---|---|
   | Timeout, unavailable, rate limited | Retried with exponential backoff (rate limits honour `Retry-After`, capped at 30 s), never past the deadline |
   | Auth, bad request | Not retried; the next fallback is used |
   | Invalid structured output | One repair turn on the same target, then the next fallback |

8. **Circuit breaker:** 3 consecutive timeouts or outages on a provider/model pair skip it for 30 s.
   Saving that provider's settings resets it.
9. **Cleans the output:** credential-shaped strings, and the provider's own key if echoed, are redacted.
10. **Logs** one row per attempt in `llm_call_logs`: provider, model, status, error type, latency,
    tokens, masked-PII count and injection flags. **Prompts and responses are never stored.**

**Structured output:**
- `manager.structured(request, PydanticModel)` sends the model's JSON Schema natively where the
  provider supports it (Ollama `format`, OpenAI `json_schema`). Otherwise it uses `json_object` or
  prompt instructions.
- The reply is always validated with Pydantic. Code fences and leading prose are tolerated.

**Mock responses** are always `is_mock=True`, and the dashboard shows them as warnings. In
production the mock provider is never used.

## Untrusted content

Documents, transaction descriptions and notes must be wrapped with
`llm.guardrails.wrap_untrusted()` before they go into a prompt. The wrapper:
- delimits the content with a random per-call tag that the data cannot close;
- neutralises fake markers inside the data;
- returns the injection scan.

Pair it with `UNTRUSTED_NOTICE` in the system prompt. Phases 5 and 6 apply this to every RAG chunk
and every tool result.

## Security

| Risk | Control |
|---|---|
| API keys in the database, UI, logs or responses | Only the variable *name* is stored; responses show `credential_status`; keys are read per call; logs, audit and responses are scanned in tests |
| Provider entry used to leak other secrets | `api_key_env` must match `*_API_KEY` or `*_API_TOKEN`, so `JWT_SECRET_KEY` is rejected |
| SSRF through `base_url` | http(s) only; https required for remote hosts (http only for localhost or LAN private IPs marked local); link-local and metadata addresses blocked; no credentials, query string or redirects |
| PII sent to external models | Masking is mandatory for non-local providers and cannot be switched off |
| Cost or latency blow-ups | Input and output limits, a per-call deadline, bounded retries, circuit breaker |
| Prompt injection | Untrusted wrapping, scan flags, LLM output never decides a score or an action |
| Provider error bodies echoing secrets | Error messages are generic and redacted; raw provider bodies are not passed through |
| Who can change models | `llm:configure` (ADMIN) only; every change is audited (`LLM_CONFIG_UPDATED`); playground use is audited without the prompt |

## Measured on this machine (Ollama 0.40.21)

| Call | Time |
|---|---|
| llama3.1:latest, first call (model load) | about 14-47 s |
| llama3.1:latest, warm short answer | about 4-16 s |
| llama3.1:latest, structured JSON assessment | about 16 s |
| qwen3:8b (`think: false`) after a model swap | about 22-76 s |

Ollama keeps one model in memory (`keep_alive: 10m`). Using different models per agent causes
swaps, and each swap costs a reload.

## Testing

- **Automated tests never call a real model.** The test app replaces provider HTTP with a fake
  transport that answers in Ollama and OpenAI formats and refuses everything else.
- **Opt-in live tests** run against your Ollama:

  ```powershell
  $env:RUN_LIVE_LLM="1"; .\.venv\Scripts\python -m pytest -m live
  $env:LIVE_OLLAMA_MODEL="qwen3:8b"   # optionally test another model
  ```

## Known limitations

- Calls are synchronous (sync `httpx`). LangChain's async methods run them in a thread pool, which
  is fine for the POC; high concurrency would need async adapters.
- The circuit-breaker state is per process.
- Name masking only covers names the caller supplies; free-text names cannot be found reliably by pattern.
- Streaming responses are not implemented, because agents need complete, validated outputs.
- Token counts come from providers. The mock counts words.
