# RepoMind Architecture

## Purpose and current scope

RepoMind is a backend for repository-grounded software assistance. It connects a
user to GitHub repositories, indexes supported source and documentation files,
retrieves relevant passages for questions, and supplies a LangGraph workflow
for analyzing pull-request diffs.

The current implementation is a Python API and agent library, not a complete
hosted product. There is no tracked frontend, OAuth flow, review HTTP endpoint,
or production identity/session layer. The diagrams and descriptions below
represent the code that exists today. Future work is called out separately.

## System context

```mermaid
flowchart LR
    C[CLI or API client] -->|HTTP / SSE| API[FastAPI application]

    subgraph Compose["Docker Compose: local development"]
        API
        REDIS[Redis service<br/>currently unused by app workflows]
    end

    API -->|SQLAlchemy / Alembic| PG[(Neon PostgreSQL)]
    API -->|REST API and Git clone/fetch| GH[GitHub]
    API -->|embeddings| FE[FastEmbed model<br/>local process/cache]
    API -->|vectors and filtered search| QD[(Qdrant Cloud)]
    API -->|answer, review, critic| GROQ[Groq API]
    API <-->|stdio tool calls/results| MCPG[GitHub MCP server subprocess]
    API <-->|stdio tool calls/results| MCPS[Repository-search MCP server subprocess]

    API -->|mounted local files| REPOS[Repository clones]
    API -->|mounted local files| BM25[BM25 indexes]
    API -->|mounted local files| CACHE[FastEmbed cache]
    MCPS -->|ownership check| PG
    MCPS -->|hybrid retrieval| QD
    MCPS -->|lexical retrieval| BM25
```

Compose starts the API and Redis. PostgreSQL and Qdrant are external services
configured through `.env`; there are no local PostgreSQL or Qdrant services in
the current `docker-compose.yml`. Redis is present in the topology but has no
current queue/cache integration.

## Main components

| Component | Location | Responsibility |
|---|---|---|
| HTTP application | `backend/app/main.py` | Creates the FastAPI app and registers health, repository, and ask routers. |
| API routes | `backend/app/api/` | Health response, repository connect/list/status, and SSE question-answering. |
| Development identity | `backend/app/api/deps.py` | Resolves `X-Dev-User` as a numeric GitHub ID to an existing `User`. |
| Persistence | `backend/app/core/db.py`, `backend/app/models/` | Async SQLAlchemy sessions and `User`/`Repo` records in PostgreSQL. |
| Repository ingestion | `backend/app/rag/clone.py`, `indexer.py` | Shallow clone/fetch, determine Git `HEAD`, chunk files, embed, store and update status. |
| Retrieval | `backend/app/rag/retriever.py`, `vector_store.py`, `bm25_index.py` | Qdrant vector search, local BM25 search, and reciprocal-rank fusion. |
| Existing Q&A route | `backend/app/api/ask.py` | Checks ownership/readiness, retrieves context, streams Groq output and citations over SSE. |
| Agent workflow | `backend/app/agents/` | LangGraph ask/review nodes, critic/retry flow, approval interrupt, finalization, runner and PostgreSQL checkpointing. |
| MCP tools | `backend/app/mcp_servers/` | GitHub diff/comment tools and user-scoped repository search. |
| Configuration and security | `backend/app/core/config.py`, `security.py` | Environment-based settings and Fernet encryption/decryption for stored GitHub tokens. |

## HTTP surface

| Method and route | Current behavior |
|---|---|
| `GET /health` | Returns application status and configured environment. It does not probe dependencies. |
| `GET /repos` | Lists repositories belonging to the resolved development user. |
| `POST /repos` | Validates GitHub repository metadata, creates or requeues a repo row, and schedules indexing in a FastAPI background task. |
| `GET /repos/{repo_id}/status` | Returns owned-repo index status and timestamp. It does not include `indexed_sha`. |
| `POST /ask` | Streams `step`, `token`, `final`, and `error` SSE events. The route uses the Phase 2 retrieval/LLM path directly. |

`X-Dev-User` is a development shim, not authentication: it is a
caller-supplied GitHub numeric ID. The matching user must already exist in the
database. The OAuth-related environment settings do not imply that OAuth
routes exist.

The LangGraph runner is available to Python callers through `run_ask`,
`run_review`, `resume_review`, and `astream_events` in
`backend/app/agents/runner.py`. These functions are **not registered as HTTP
routes**.

## Repository indexing flow

```mermaid
sequenceDiagram
    participant Client
    participant API as FastAPI /repos
    participant DB as Neon PostgreSQL
    participant GH as GitHub
    participant Clone as Local clone
    participant Embed as FastEmbed
    participant Q as Qdrant Cloud
    participant BM as Local BM25

    Client->>API: POST /repos (full_name, X-Dev-User)
    API->>DB: Resolve user; create/update Repo as queued
    API->>GH: GET /repos/{owner}/{repo}
    API-->>Client: 201 queued
    API->>DB: Set indexing; clear indexed_sha
    API->>GH: Shallow clone or fetch
    API->>Clone: Read HEAD with git rev-parse
    API->>Clone: Filter and chunk supported files
    loop batches
        API->>Embed: Embed chunk text
        API->>Q: Upsert vectors and payload
    end
    API->>BM: Save local BM25 corpus
    API->>DB: Set ready, indexed_at, indexed_sha
```

Indexing runs in the API process as a FastAPI background task; it is not a
durable queue job. The repo's persisted SHA is captured from the fetched clone
and stored only after the vector and lexical indexing work succeeds. Re-index
sets the SHA to null while work is in progress; failures set status to `failed`.
Existing rows marked `ready` from before SHA support can therefore have a null
SHA until re-indexed.

Source filtering, language detection, and chunking are implemented in
`backend/app/rag/clone.py` and `chunker.py`. Python uses AST-aware chunking;
other supported formats use line windows. FastEmbed vectors are stored in a
Qdrant collection named `repo_{user_id}_{repo_id}` with user/repo payload
filters. BM25 documents are stored beneath the configured `indexes_root`.

## Ask flow

1. `POST /ask` resolves the development user and checks that the requested
   repository belongs to that user and has `index_status == "ready"`.
2. `hybrid_search` embeds the question, queries Qdrant with user/repo filters,
   queries the matching local BM25 index, and combines rankings with reciprocal
   rank fusion.
3. The route formats retrieved chunks as context and streams a Groq response.
   The route's citations are built from the retrieved chunks.

The LangGraph ask flow is separate from the HTTP route. It uses typed
`AgentState`, the shared retriever, an agent node, a structured critic, up to
one retry, and deterministic final citation validation. The graph runner also
supports LangChain's v2 event stream.

## Pull-request review flow

The review graph currently follows this path:

```mermaid
flowchart LR
    S([START]) --> R[router]
    R --> RET[retriever<br/>fetch diff + search context]
    RET --> A[agent<br/>analysis + structured review draft]
    A --> C[critic]
    C -->|critic fails and retry available| TRY[retry counter] --> A
    C -->|ask mode| F[finalize]
    C -->|review mode| I{{human approval interrupt}}
    I -->|resume with decision/edits| F
    F --> E([END])
```

In review mode, the retriever calls the GitHub MCP `get_diff` tool using the
ephemeral runtime context, parses changed files and added line numbers, then
retrieves repository context. The agent can use a model-bound `search_code`
tool whose wrapper supplies the trusted user/repository IDs. The critic
evaluates grounding and actionability. Finalization drops citations not
represented by retrieved chunks and review comments not on added diff lines.

`run_review` pauses with a `thread_id`; `resume_review` uses that same ID to
continue. Approval is currently a graph decision only. The runner does not
invoke `post_review_comment`, and the API has no review/approval endpoint.
Therefore an approved graph review does not yet create a GitHub comment.

## Persistence and data model

### Application tables

- **`users`**: database ID, unique GitHub numeric ID, username, and
  `encrypted_token`. The token is encrypted/decrypted with the configured
  Fernet key.
- **`repos`**: owner/name, owning user, index status, indexed timestamp, and
  nullable `indexed_sha`; `(user_id, full_name)` is unique.

Alembic creates the initial schema and adds `repos.indexed_sha` in revision
`c2b7a91d4e60`.

### Agent checkpoints

`postgres_checkpointer()` opens a PostgreSQL connection and runs the
LangGraph checkpointer's idempotent `setup()`. Runner calls use the same
`thread_id` in the checkpointer config; a later runner/connection can resume a
paused graph. `github_token` belongs to the runtime context, not `AgentState`.
The PostgreSQL integration test verifies a review resumes from a new runner and
checks the persisted checkpoint for the test token and token field.

### Local files and external stores

- `backend/.repos/{user_id}/{repo_id}`: shallow working clone.
- `backend/.indexes/{user_id}/{repo_id}.bm25`: pickled BM25 documents/corpus.
- `backend/.cache/`: cached FastEmbed model files.
- Qdrant Cloud: vector collection and chunk payloads.
- Neon PostgreSQL: application records and LangGraph checkpoint tables.

## Trust and security boundaries

- Current API identity is the development-only `X-Dev-User` header. Do not
  expose this configuration as production authentication.
- GitHub tokens are stored encrypted in the `users` table. The caller must
  provision the user record; OAuth and token lifecycle routes are not present.
- Review graph credentials are supplied in LangGraph runtime context and are
  not part of the typed checkpoint state.
- The GitHub MCP server defines both `get_diff` and `post_review_comment`.
  The graph currently fetches diffs directly through a server-side node; it
  does not expose the token-bearing diff tool to the model's bound tool list.
- `.env` is ignored by Git. Never commit or paste real tokens, database URLs,
  Qdrant keys, or Groq keys into documentation, logs, or reviews.

## Known limitations and future boundaries

- No frontend, OAuth, JWT session flow, or production authentication.
- No HTTP review endpoint, approval endpoint, or connection from approval to
  GitHub comment posting.
- Repository indexing runs in-process and can be interrupted by API restarts;
  Redis is not currently used for durable jobs.
- `/health` is liveness-only; it does not report dependency readiness.
- The repository status response omits `indexed_sha`; inspect PostgreSQL or
  compare the value through a trusted admin workflow.
- The MCP host cache exists in `backend/app/mcp_client/client.py`; the current
  LangGraph nodes load their needed tools directly.

These are implementation facts, not claims that the future capabilities are
already delivered.
