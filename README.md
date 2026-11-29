# RepoMind

RepoMind is a repository-aware code assistant. It indexes source and
documentation from GitHub repositories, retrieves relevant code for questions,
and includes a checkpointed LangGraph workflow for analyzing pull-request
diffs.

The current codebase is a Python backend and agent library. It does not include
a frontend, GitHub OAuth sign-in, production authentication, or an HTTP review
and approval API.

## What it does

- Connects GitHub repositories and indexes supported text and code files.
- Combines Qdrant vector search with a local BM25 index for retrieval.
- Streams repository-grounded answers from `POST /ask`.
- Provides Python `AgentRunner` ask and pull-request review workflows.
- Pauses reviews for a decision and resumes them with the same `thread_id`,
  persisting graph checkpoints in PostgreSQL.
- Records the indexed Git `HEAD` in `repos.indexed_sha` after successful
  indexing.

Review and approval are currently exposed through the Python runner, not an
HTTP route. Approving a review does not post a GitHub comment.

## Architecture and documentation

- [Architecture](docs/architecture.md) — components, diagrams, workflows,
  persistence, and implementation boundaries.
- [Startup and validation](docs/startup-and-validation.md) — environment
  setup, user provisioning, startup, indexing checks, and test commands.
- [Project status and layout](PROJECT.md) — current capabilities, API surface,
  repository structure, and known gaps.

## Requirements

- Docker Desktop with Docker Compose v2.
- Neon PostgreSQL, configured with `DATABASE_URL`.
- A reachable Qdrant Cloud cluster, configured with `QDRANT_URL` and
  `QDRANT_API_KEY`.
- GitHub credentials for repositories to index.
- A Groq API key for live ask and agent model calls.

The Compose file starts the API and Redis. PostgreSQL and Qdrant are external
services; Compose does not start local instances of either. Redis is currently
unused by application workflows.

## Quick start

From the repository root, create a local environment file if needed:

Git Bash:

```bash
if [ ! -f .env ]; then cp .env.example .env; fi
```

PowerShell:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Edit `.env` with valid service URLs, API keys, and application secrets. Never
commit `.env` or paste credentials into chat or logs. Follow the
[startup guide](docs/startup-and-validation.md) for generating secrets,
provisioning a development user, and verifying all dependencies.

Start the API and Redis:

```bash
docker compose up -d --build
docker compose ps
```

The API applies Alembic migrations during startup. Check its liveness endpoint:

```bash
curl -i http://localhost:8000/health
```

In PowerShell, use `curl.exe -i http://localhost:8000/health`. This endpoint
only confirms that the API responds; it does not verify connectivity to
PostgreSQL, Qdrant, GitHub, or Groq.

## API overview

The API is served at `http://localhost:8000`.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness response. |
| `GET` | `/repos` | List the current development user's repositories. |
| `POST` | `/repos` | Connect and queue indexing for a GitHub repository. |
| `GET` | `/repos/{repo_id}/status` | Read repository indexing status. |
| `POST` | `/ask` | Stream a repository-grounded answer over SSE. |

Repository routes currently use the development-only `X-Dev-User` header with
a numeric GitHub ID. A matching user row must already exist, with the GitHub
token stored encrypted. This is not production authentication; see the
[startup guide](docs/startup-and-validation.md) before connecting a repository.

## Agent runner

Python callers can use [`AgentRunner`](backend/app/agents/runner.py) or the
module-level async helpers `run_ask`, `run_review`, and `resume_review`.
`run_review` returns the review thread ID and pause state; resume the review
with that same ID. The PostgreSQL-backed checkpointer allows a later runner
connection to continue the workflow.

Review credentials are passed as ephemeral runtime context rather than graph
state. The review runner does not expose an HTTP endpoint or submit comments to
GitHub.

## Tests

Run the backend test suite in the API container:

```bash
docker compose exec api pytest -q
```

The PostgreSQL checkpoint integration test requires `DATABASE_URL` to point to
a PostgreSQL database. Use a development/test database, not production. For
additional validation and troubleshooting steps, see the
[startup and validation guide](docs/startup-and-validation.md).

## Repository layout

```text
backend/
  app/
    agents/       LangGraph workflows, runner, state, and checkpointer
    api/          FastAPI routes and development identity
    core/         Settings, database access, logging, and token encryption
    mcp_servers/  GitHub and repository-search MCP tools
    models/       SQLAlchemy entities
    rag/          Cloning, indexing, embeddings, and retrieval
    schemas/      API request and response models
  alembic/        Database migrations
  tests/          Backend tests
docs/
  architecture.md
  startup-and-validation.md
docker-compose.yml
```
