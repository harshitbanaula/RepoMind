# RepoMind

RepoMind is a repository-aware code assistant. It indexes source from connected
GitHub repositories, retrieves relevant code for questions, and provides a
checkpointed LangGraph workflow for analyzing pull-request diffs. The current
product is a backend/API; there is no tracked frontend or OAuth sign-in flow.

## Current status

**Phase 4 agent orchestration is implemented.** The graph supports ask and
pull-request review workflows, a one-retry critic loop, deterministic citation
and changed-line validation, PostgreSQL checkpoints, and pause/resume across
runner instances. Review credentials are passed as ephemeral runtime context,
not part of `AgentState`; a PostgreSQL integration test verifies a paused review
can resume through a new runner and that the checkpoint does not contain its
test token.

Repository indexing records the Git `HEAD` SHA as `repos.indexed_sha` when an
index completes. The Alembic migration adds the nullable column for existing
deployments.

The current tests were run in the API container against PostgreSQL: **20 passed**.
The pytest-asyncio fixture-loop-scope warning is non-blocking.

## Capabilities

- Connect, list, and check the indexing status of a user's repositories.
- Clone/fetch GitHub repositories, chunk supported text/code files, create
  FastEmbed vectors, write vectors to Qdrant, and persist a local BM25 corpus.
- Answer repository questions through `POST /ask` using hybrid retrieval and
  streamed Groq output with source citations.
- Run ask/review LangGraph workflows through the Python `AgentRunner`.
- Retrieve a pull-request diff through the GitHub MCP server, search the
  user's indexed repository through the repository-search MCP server, pause a
  review for approval, and resume it with a decision.
- Validate answer citations and review comment locations against retrieved
  chunks and added diff lines before finalizing graph output.

## HTTP API

| Method and path | Behavior |
|---|---|
| `GET /health` | Returns application health metadata. This is a liveness response; it does not verify database, Qdrant, Redis, GitHub, or Groq connectivity. |
| `GET /repos` | Lists repositories belonging to the current development user. |
| `POST /repos` | Checks GitHub repository metadata and queues indexing as a FastAPI background task. |
| `GET /repos/{repo_id}/status` | Returns the owned repository's index status and indexed timestamp. It does not return `indexed_sha`. |
| `POST /ask` | Streams retrieval, token, final, and error events over SSE. |

The current identity dependency is a development shim: `X-Dev-User` must contain
the user's numeric GitHub ID, and a matching `users` row must already exist.
OAuth routes and production authentication are not implemented.

**Review is not exposed as an HTTP API.** `run_review` pauses and
`resume_review` resumes through `app.agents.runner`; the FastAPI app does not
register review routes. The graph does not post GitHub comments on approval.
The standalone GitHub MCP server has a `post_review_comment` tool, but no
current review route/runner connects approval to that write operation.

## Runtime architecture

- **API:** FastAPI and Uvicorn, built from `backend/Dockerfile`.
- **Relational database:** external Neon PostgreSQL, configured by
  `DATABASE_URL`. SQLAlchemy/Alembic store users and repositories; LangGraph's
  `AsyncPostgresSaver` creates and uses its checkpoint tables.
- **Vector retrieval:** external Qdrant Cloud, configured by `QDRANT_URL` and
  `QDRANT_API_KEY`.
- **Lexical retrieval and clones:** BM25 files, repository clones, and
  FastEmbed model cache are stored under mounted `backend/.indexes`,
  `backend/.repos`, and `backend/.cache` directories.
- **Models:** FastEmbed creates embeddings locally; Groq supplies answer,
  review, and critic model calls.
- **MCP:** GitHub and repository-search servers communicate over stdio. The
  graph nodes load the tools they need; review diff retrieval is invoked by
  application code rather than exposed as a model-selected tool.
- **Redis:** Compose starts Redis, but current application code does not use it
  for jobs or caching. Indexing uses in-process FastAPI background tasks.

The Compose file starts the API and Redis. Neon PostgreSQL and Qdrant Cloud are
external dependencies; Compose does not start local PostgreSQL or Qdrant
services. See [the architecture guide](./docs/architecture.md) for diagrams,
data flows, persistence, security boundaries, and known limitations.

## Repository layout

| Path | Responsibility |
|---|---|
| `backend/app/api/` | Health, repository, and ask HTTP routes plus the development-user dependency. |
| `backend/app/agents/` | Typed LangGraph state, workflow graph/nodes, runner, event helper, and PostgreSQL checkpointer. |
| `backend/app/rag/` | GitHub API access, clone/fetch, chunking, embeddings, Qdrant, BM25, indexing, and hybrid retrieval. |
| `backend/app/mcp_servers/` | GitHub PR and user-scoped repository-search MCP tools. |
| `backend/app/mcp_client/` | Cached host-side MCP tool loader. |
| `backend/app/core/` | Settings, SQLAlchemy engine/session, logging, and Fernet token encryption. |
| `backend/app/models/`, `backend/app/schemas/` | SQLAlchemy entities and Pydantic API contracts. |
| `backend/alembic/` | Database migrations, including `repos.indexed_sha`. |
| `backend/tests/` | Unit, API, graph, and PostgreSQL-backed checkpoint integration tests. |
| `docker-compose.yml`, `backend/Dockerfile` | API/Redis development runtime and Python container image. |
| `.env.example` | Configuration template; replace all placeholders locally and never commit real credentials. |
| `docs/architecture.md` | Detailed implemented architecture and system boundaries. |
| `docs/startup-and-validation.md` | Startup, configuration, API smoke checks, indexing, and test commands. |

## Important implementation boundaries

- Repository ownership checks use the database `user_id`. The development
  header is not a production authentication mechanism.
- GitHub credentials are stored encrypted in `users.encrypted_token`. The
  caller must provision an existing user because OAuth/user registration is
  not implemented.
- Indexing sets `index_status` to `indexing`, clears the previous
  `indexed_sha`, fetches the repository, records its `HEAD`, builds both
  retrieval indexes, then marks the row `ready` with the SHA. A failed
  re-index leaves status `failed` and the SHA null.
- A repository may show `ready` with a null SHA if it was indexed before the
  migration/implementation. Re-index it before treating its SHA as verified.
- The agent checkpointer persists graph state and interrupt/resume data in
  PostgreSQL. The GitHub token is supplied through runtime context and is
  excluded from typed graph state.
- The graph's approval interrupt is a workflow boundary only. It does not
  itself authorize a caller, expose a route, or post comments.
- `/health` confirms that FastAPI responds; dependency readiness must be
  checked separately.

## Next work

The codebase does not yet include a browser UI, GitHub OAuth flow, production
session/authentication, HTTP review/approval endpoints, or a durable indexing
queue. These are future implementation tasks, not current capabilities.

For exact setup and verification commands, follow
[the startup and validation guide](./docs/startup-and-validation.md).
