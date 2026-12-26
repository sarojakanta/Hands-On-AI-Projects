# RAG Architecture (Phase 5)

The knowledge base stores bank policies, procedures, playbooks and past cases. Users search it,
and get answers that cite their sources. Only **approved, current** versions are retrieved, and
only by roles the document allows. Retrieved text is treated as untrusted data.

## Components

| Module | Responsibility |
|---|---|
| `rag/extract.py` | Validates uploads by content and extracts text from PDF (per page), DOCX (headings, paragraphs, tables), TXT and Markdown (per heading) |
| `rag/chunking.py` | Section-aware chunks (1,200 characters, 200 overlap by default); each keeps its page and heading |
| `rag/embeddings.py` | Ollama (`qwen3-embedding:0.6b`, default), Sentence Transformers (in-process), and a hash embedder for offline tests |
| `rag/store.py` | ChromaDB persistent collection (cosine), one collection per embedding model; role, approval and current-version filters applied before ranking |
| `rag/index.py` | Process-wide embedder and store, created on first use |
| `services/knowledge_service.py` | Upload, versions, approval, metadata, deletion, re-indexing, search, cited answers |
| `api/routes/knowledge.py` | 14 endpoints |
| `dashboards/views/knowledge.py` | Knowledge Base page: Search, Ask, Documents, Upload |

## Document lifecycle

```mermaid
stateDiagram-v2
    [*] --> DRAFT: upload (validated, extracted, chunked, embedded)
    DRAFT --> APPROVED: approve (knowledge:manage)
    DRAFT --> REJECTED: reject (comment required, chunks deleted)
    APPROVED --> ARCHIVED: a newer version is approved, or withdraw
    note right of APPROVED: only APPROVED + current versions are retrievable
```

- **New versions:** uploading a new version leaves the approved one serving searches until the new
  version is approved. Approving archives the old version.
- **Approval checks:** a version can be approved only if it indexed successfully and was embedded with
  the active embedding model.
- **Four-eyes option:** `RAG_REQUIRE_SEPARATE_APPROVER=true` stops uploaders from approving their own documents.
- **Duplicates:** identical files are refused (SHA-256), unless the earlier copy was rejected.
- **Storage:** files are kept at `data/uploads/<document_id>/v<n>.<ext>`. The client's filename is
  only a display label, so path traversal is impossible.
- **Audit:** every step is audited (`KNOWLEDGE_UPLOADED`, `_APPROVED`, `_REJECTED`, `_UPDATED` and `_DELETED`).

## Upload validation

| Check | Rejects |
|---|---|
| Extension allow-list | Anything other than `.pdf`, `.docx`, `.txt`, `.md` |
| Content matches type | Text renamed to `.pdf`, non-zip files named `.docx`, zips that are not Word documents |
| Size limits | More than `RAG_MAX_UPLOAD_MB` (20 MB); the upload is read in bounded form |
| DOCX safety | Over 50 MB uncompressed (zip bomb), over 2,000 entries, macros (`vbaProject.bin`) |
| PDF safety | Encrypted, over 500 pages, unreadable; scanned PDFs without a text layer (OCR is not supported) |
| Text files | Binary content; decodes UTF-8, UTF-16 (with BOM) and Windows-1252 |

## Retrieval

```mermaid
sequenceDiagram
    participant U as User / agent
    participant S as KnowledgeService
    participant E as Embedder
    participant C as ChromaDB
    participant D as Database
    U->>S: search(query, categories)
    S->>S: permission check (knowledge:read)
    S->>E: embed(query)
    S->>C: query(top_k x 3, where approved, current, role in user roles, category)
    S->>D: re-check every hit: version approved, still current, roles allowed
    S->>S: score = 0.8 x cosine + 0.2 x keyword overlap, drop below RAG_MIN_SCORE
    S-->>U: top_k citations S1..Sn (title, version, page, heading, score, text, injection flags)
```

**Defence in depth:** the database, not the vector metadata, decides what may be returned. A stale
or forged Chroma entry (the test `test_vector_metadata_tampering_is_caught_by_database_check`
marks a draft as approved in Chroma) is still excluded.

**Role filtering:** each chunk carries one `role_<ROLE>` flag per allowed role. Changing a
document's roles updates its chunks immediately.

**Exact ranking (Phase 9):** when the chunks a user may read number at most
`RAG_EXACT_SEARCH_MAX_CHUNKS` (20,000), they are ranked by exact cosine similarity instead of
Chroma's approximate (HNSW) index. In the full test suite, one 1,251-chunk draft upload made the
filtered HNSW query return **no** hits although an approved chunk existed, so approved policies
became unsearchable. Filters always held: nothing unapproved leaked. Above the threshold the HNSW
index is used, with the same filters.

## Cited answers (`POST /knowledge/ask`)

1. Retrieve sources as above. **If none match, the LLM is not called**, and the answer says so.
2. Wrap each source in `wrap_untrusted()` blocks with random tags. The system prompt says that text
   inside those blocks is data and must never be followed.
3. Ask the model, through the `LLMManager` (default scope), for structured output:
   `{answer, cited_sources, insufficient_context}`.
4. Check the reply deterministically:
   - **citations:** sources the model mentions but was not given (for example `[S9]`) produce a warning;
   - **no citations:** an answer that cites nothing produces a warning;
   - **figures:** every number or time limit in the answer must appear in the sources, otherwise it
     produces a warning;
   - **injection:** sources with instruction-like text are listed;
   - **mock:** mock answers are flagged.

The figures check exists because of a real case on this machine: llama3.1 8B answered "within 1
hour" while the cited policy said 30 minutes. The answer is kept, but marked so the analyst checks it.

The prompt puts the sources first and the question last, with an example output. With a
rules-only prompt, llama3.1 returned the field name instead of an answer.

## Prompt-injection controls

| Stage | Control |
|---|---|
| Upload | The whole text is scanned. Flags are stored on the version and shown in the UI. **Approval needs a review comment of at least 10 characters** |
| Index | Each chunk records its own flags |
| Answer | Sources sit inside random-tag untrusted blocks, and fake markers inside the data are neutralised. Flagged sources produce warnings |
| Architecture | Answers are advisory: they cannot change scores or take actions. Actions need the Policy Enforcement Engine and human approval |

The `approval_bypass` pattern was tightened after the sample policies triggered it on ordinary
wording such as "needs a second authorised person to approve it". A regression test checks that
none of the sample documents are flagged.

## Embedding models

| Setting | Default | Notes |
|---|---|---|
| `RAG_EMBEDDING_PROVIDER` | `ollama` | `ollama`, `sentence_transformers` or `hash` (tests only: it matches words, not meaning) |
| `RAG_EMBEDDING_MODEL` | `qwen3-embedding:0.6b` | e.g. `sentence-transformers/all-MiniLM-L6-v2` |
| `RAG_CHUNK_CHARS` / `RAG_CHUNK_OVERLAP` | 1200 / 200 | |
| `RAG_MIN_SCORE` / `RAG_TOP_K` | 0.45 / 5 | |

Each embedding model has its own Chroma collection, so vectors never mix. After changing the model,
run `python -m app.cli reindex-knowledge`, or use **Re-index now** in the UI. Versions embedded with
another model show up as needing re-indexing and cannot be approved until they are re-indexed.

The embedding model is set in the environment rather than in the UI. Switching it
changes every vector, so it is an operational step, not a setting to flip at runtime.

## Sample content

`python -m app.cli seed-knowledge` uploads and approves 8 short, **fictional** Synthbank documents
from `data/sample_knowledge/`, one per category. The historical case is restricted to ADMIN and
FRAUD_ANALYST. These documents are not real regulatory guidance.

## Measured on this machine

| Operation | Time |
|---|---|
| Seed 8 documents (42 chunks) with Ollama `qwen3-embedding` | about 45 s |
| Search (query embedding plus Chroma) | about 2.7 s |
| Cited answer with llama3.1 (3 sources) | about 40-95 s |

## Known limitations

- There is no OCR for scanned PDFs.
- Search is vector plus keyword overlap, with no cross-encoder re-ranker.
- Chroma writes are not part of the database transaction. The database check makes leftover chunks
  harmless, but they take up space until the next re-index or deletion.
- The small local model can give vague or misquoted answers. The warnings catch citation and figure
  problems, not every misstatement, so answers are drafts that an analyst must check.
- Chroma runs embedded, with one writer process. A shared deployment needs Chroma server mode or another vector database.
