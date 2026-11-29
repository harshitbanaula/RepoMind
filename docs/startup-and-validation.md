# Startup and Validation Guide

This guide covers the current Docker Compose setup on Windows using Git Bash.
The same Docker commands work in PowerShell; shell-specific examples are
labelled. Compose starts the API and Redis. PostgreSQL (Neon) and Qdrant Cloud
must be configured as external services.

## 1. Prerequisites

- Docker Desktop with Docker Compose v2 running.
- Git Bash or PowerShell.
- A development Neon PostgreSQL database and Qdrant Cloud cluster.
- GitHub credentials with access to the repositories to be indexed.
- A Groq API key for `/ask` and live graph-model calls.

Use a **development** database for tests. The PostgreSQL agent integration test
creates checkpointer tables and test checkpoint rows (then cleans up its
thread); do not point test runs at a production database.

## 2. Create and configure `.env`

From the repository root, copy the example only if you do not already have a
local `.env`.

Git Bash:

```bash
test -f .env || cp .env.example .env
```

PowerShell:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Edit `.env` locally. Do not paste it into chat, commit it, or print it in
terminal output. Replace all placeholder values.

### Required external service settings

- `DATABASE_URL`: Neon PostgreSQL URL using the async SQLAlchemy driver, for
  example the form `postgresql+asyncpg://...`. URL-encode special characters in
  the username/password. The example uses `ssl=require`; the checkpointer
  adapter translates this to the psycopg SSL parameter it requires.
- `QDRANT_URL` and `QDRANT_API_KEY`: use the active Qdrant Cloud endpoint and
  key from that cluster. A deleted/paused cluster or stale endpoint causes
  vector upserts to fail. Do not replace the Cloud URL with
  `http://qdrant:6333` unless intentionally switching the app to a local
  Qdrant service; the current Compose file does not define one.
- `REDIS_URL`: for the Compose Redis service, use `redis://redis:6379/0`.
- `GROQ_API_KEY`: required for live ask/agent model calls.

### Application secrets

Set unique, random values for `SECRET_KEY` and `JWT_SECRET`. Generate a
Fernet-compatible value for `FERNET_KEY`. After building the API image, these
commands generate values without requiring host Python packages:

```bash
docker compose build api
docker compose run --rm --no-deps --entrypoint python api -c "import secrets; print(secrets.token_urlsafe(48))"
docker compose run --rm --no-deps --entrypoint python api -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
docker compose run --rm --no-deps --entrypoint python api -c "import secrets; print(secrets.token_urlsafe(48))"
```

Use the first random value for `SECRET_KEY`, the Fernet value for `FERNET_KEY`,
and the final random value for `JWT_SECRET`. Copy them directly into `.env`;
never share the generated values.

### GitHub development identity

The current API does not have OAuth or a user registration endpoint. For
repository routes, a corresponding `users` row must already exist and contain
the GitHub numeric ID plus a Fernet-encrypted GitHub token. Requests identify
that row with `X-Dev-User: <github numeric id>`. This is a development-only
mechanism, not production authentication.

Do not store a raw token in SQL. Use the application's `encrypt_token` helper
in a trusted local provisioning step. If the token is changed, update the
encrypted database value as well; changing an environment variable alone does
not update `users.encrypted_token`.

For a local development database with no user row, the following one-time
interactive setup creates or updates the user. Run it from a TTY so `getpass`
can hide the PAT input. First start the API as described below, then:

```bash
docker compose exec -it api python
```

At the Python `>>>` prompt, enter these lines one at a time. When the hidden PAT
prompt appears, type/paste the token and press Enter; the characters will not
be echoed:

```python
from getpass import getpass
import psycopg
from app.agents.checkpointer import _psycopg_dsn
from app.core.config import get_settings
from app.core.security import encrypt_token
github_id = int(input("GitHub numeric ID: "))
username = input("GitHub username: ").strip()
token = getpass("GitHub PAT (input hidden): ")
conn = psycopg.connect(_psycopg_dsn(get_settings().database_url))
result = conn.execute("INSERT INTO users (github_id, username, encrypted_token) VALUES (%s, %s, %s) ON CONFLICT (github_id) DO UPDATE SET username = EXCLUDED.username, encrypted_token = EXCLUDED.encrypted_token", (github_id, username, encrypt_token(token)))
conn.commit()
print("Rows updated:", result.rowcount)
conn.close()
del token
exit()
```

Keep the same `FERNET_KEY` for as long as encrypted user tokens remain in the
database; changing it makes existing ciphertext undecryptable. Never pass the
PAT as a command-line argument or print it.

The OAuth-related variables in `.env.example` are configuration placeholders;
OAuth routes are not implemented.

## 3. Start the services

From the repository root:

```bash
docker compose up -d --build
docker compose ps
```

The expected Compose services are `api` and `redis`. Neon PostgreSQL and
Qdrant Cloud are external, so they will not appear in `docker compose ps`.
The API container applies Alembic migrations before starting Uvicorn.

Check startup logs:

```bash
docker compose logs --tail=100 api
```

Check the current migration:

```bash
docker compose exec api alembic current
```

To re-apply migrations explicitly:

```bash
docker compose exec api alembic upgrade head
```

## 4. Check API liveness

Git Bash:

```bash
curl -i http://localhost:8000/health
```

PowerShell:

```powershell
curl.exe -i http://localhost:8000/health
```

Expect HTTP 200 and a small JSON response such as `{"status":"ok","env":"dev"}`.
This endpoint checks only that the application responds; it is not a
PostgreSQL, Redis, or Qdrant readiness check.

For ongoing API logs:

```bash
docker compose logs -f api
```

## 5. Connect and index a repository

Use a GitHub numeric ID that already exists in `users`. Choose a repository
the stored token can access and that contains supported text/code files.

```bash
curl -i -X POST "http://localhost:8000/repos" \
  -H "Content-Type: application/json" \
  -H "X-Dev-User: <github_numeric_id>" \
  -d '{"full_name":"<owner>/<repo>"}'
```

Replace both placeholders; do not include the angle brackets. HTTP 201 with
`index_status: "queued"` means the request was accepted, not that indexing
finished.

Poll the status endpoint:

```bash
curl -i "http://localhost:8000/repos/<repo_id>/status" \
  -H "X-Dev-User: <github_numeric_id>"
```

Expected progression is `queued` → `indexing` → `ready`. If it becomes
`failed`, inspect the API logs for the `index_failed` event and exception.
Common causes include a revoked/unauthorized GitHub token, missing Qdrant Cloud
connectivity/API key, embedding-provider failure, or no indexable files.

To confirm the indexed SHA, run this query in the Neon SQL editor:

```sql
SELECT id, user_id, full_name, index_status, indexed_at, indexed_sha
FROM repos
ORDER BY id;
```

For each active `ready` row, `indexed_sha` should be non-null. Compare it to
the actual cloned repository HEAD. In Git Bash, disable MSYS path conversion:

```bash
MSYS_NO_PATHCONV=1 docker compose exec api git -C /app/.repos/<user_id>/<repo_id> rev-parse HEAD
```

Replace the IDs with values from the SQL query. The command output must match
that row's `indexed_sha`. This path assumes the default `repos_root` of
`/app/.repos`; if `REPOS_ROOT` is customized, use that configured container
path instead.

The status HTTP response currently omits `indexed_sha`; query the database to
verify it. A legacy row can remain `ready` with a null SHA if it has not been
re-indexed since SHA tracking was added.

## 6. Exercise repository Q&A

With an indexed `ready` repo, valid `GROQ_API_KEY`, and valid development
identity:

```bash
curl -N -X POST "http://localhost:8000/ask" \
  -H "Content-Type: application/json" \
  -H "X-Dev-User: <github_numeric_id>" \
  -d '{"repo_id":<repo_id>,"question":"Summarize the main purpose of this repository.","top_k":8}'
```

The stream emits retrieval progress, token deltas, and a final answer with
citations. The numeric placeholders in the JSON body must be replaced with
numbers, without quotes or angle brackets.

## 7. Run tests

Run the full backend suite in the API container:

```bash
docker compose exec api pytest -q
```

Run agent-focused tests:

```bash
docker compose exec api pytest -q tests/test_agents.py
```

When `DATABASE_URL` is PostgreSQL, the agent tests include the PostgreSQL
integration case: a review pauses, a new `AgentRunner`/database connection
resumes the same `thread_id`, and the saved checkpoint is checked for the test
token. With a non-PostgreSQL URL, that integration case is skipped; use a
dedicated development PostgreSQL database to claim PostgreSQL integration
coverage.

The pytest-asyncio fixture-loop-scope warning is currently non-blocking.

## 8. Rebuild, restart, and stop

After Python source changes, rebuild and recreate the API:

```bash
docker compose up -d --build api
```

After `.env` changes, recreate the API so Compose passes the new environment:

```bash
docker compose up -d --force-recreate api
```

Stop the local Compose services:

```bash
docker compose down
```

This stops the API and Redis containers. It does not stop or delete the
external Neon database or Qdrant Cloud cluster.

## Troubleshooting checklist

- **API container exits:** `docker compose logs --tail=200 api`; check required
  settings and Alembic errors. Redact credentials before sharing logs.
- **GitHub 401:** verify the user row's GitHub ID matches `X-Dev-User`, and
  replace a revoked/invalid stored token using encrypted provisioning.
- **GitHub 404/403:** verify repository spelling and the token's access to that
  repository.
- **Qdrant `ConnectError`:** check the active Cloud endpoint, Cloud API key,
  cluster state, and outbound network from the API container. A healthy local
  `localhost:6333` does not prove that the configured Cloud cluster is
  reachable.
- **Index status `failed`:** inspect the exception around `index_failed`;
  `queued` only confirms that FastAPI accepted the background task.
- **SHA is null on `ready`:** re-index the repo, then compare the persisted SHA
  with the clone's `git rev-parse HEAD`.
- **Ask returns HTTP 409:** the repo is not `ready`; wait for indexing or
  resolve the indexing failure first.
