# RAGged

Personal document Q&A: register, create a thread, upload PDF/DOCX/TXT/RTF, ask questions against **that thread**. One public HTTP port via Docker Compose.

This is a Compose app: FastAPI (`api/`), Webpack React (`web/`), Postgres/pgvector. There is no Vite or Supabase runtime.

## Quick start

Prerequisites: Docker. A chat API key (OpenAI, [xAI/Grok](https://console.x.ai), or [Anthropic](https://console.anthropic.com)) is needed to **answer** questions (and to rewrite follow-ups into the thread’s vocabulary). Uploads embed on-server with a local MiniLM model and do not need a cloud key.

```bash
cp .env.example .env
# set JWT_SECRET to a random value, e.g. python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
# (and optionally OPENAI_API_KEY / XAI_API_KEY / ANTHROPIC_API_KEY)
docker compose up --build
```

Open **http://localhost:8080/**. Register, paste keys under **API keys**, create a thread, upload a file, ask a question.

Health: `GET http://localhost:8080/api/health` → `{"status":"ok"}`.
Readiness (including PostgreSQL): `GET http://localhost:8080/api/ready` →
`{"status":"ok"}`, or 503 when the database pool is exhausted. The `api` container health check uses readiness.

Uploads are embedded off the request path. `POST /api/threads/{id}/documents` returns the documents with 200, or 202 when they are queued behind other ingests; poll any document still in `processing` via `GET /api/threads/{id}/documents/{doc_id}`.

Compose builds `DATABASE_URL` from `POSTGRES_*`. Do not set `DATABASE_URL`, `VITE_*`, or `NEXT_PUBLIC_*`.

## Environment

| Variable | Purpose |
| --- | --- |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | Database; Compose interpolates these into `DATABASE_URL` |
| `JWT_SECRET` | Required, ≥ 32 random characters. Signs sessions and seals stored provider keys; the API refuses to start when it is unset or a published placeholder |
| `OPENAI_API_KEY` | Optional operator key for OpenAI **chat**, used only by the bootstrapped operator account. Other users paste their own keys in the UI |
| `XAI_API_KEY` | Optional operator key for Grok chat (operator account only) |
| `ANTHROPIC_API_KEY` | Optional operator key for Claude chat (operator account only) |
| `OPERATOR_ACCOUNT_EMAIL` | Address of the one account allowed to use the operator keys above. Empty (default) = nobody. Public registration refuses this address; create the account with `docker compose exec api python -m app.bootstrap_operator` (see below) |
| `LLM_REQUEST_BUDGET_PER_USER` | Max requests per user per window: one per question (charged before embedding, with or without a chat key) plus each chat-provider call (rewrite, grading, answer). Default `300` |
| `MAX_CONVERSATION_ROWS_PER_USER` | Max stored messages per user across all threads. Each question stores two; past the cap questions get `429`. Default `10000` |
| `LLM_TOKEN_BUDGET_PER_USER` | Max reserved `max_tokens` per user per window. Default `300000` |
| `LLM_BUDGET_WINDOW_SECONDS` | Budget window length. Default `86400` (one day). Over-budget questions get `429` |
| `EMBEDDING_PROVIDER` | `local` (default) or `stub` (tests). Local = `all-MiniLM-L6-v2` (384-d) |
| `INGEST_MAX_CONCURRENT` / `INGEST_MAX_CONCURRENT_PER_USER` | Documents embedded at once per API process, overall (default 2) and per user (default 1) |
| `MAX_CONCURRENT_UPLOADS` / `UPLOAD_SLOT_WAIT_SECONDS` | Document upload bodies read at once per API process (default 4). A further upload waits up to `UPLOAD_SLOT_WAIT_SECONDS` (default 10) for a slot, then gets `503` with `Retry-After`. Each file part is cut off with `413` once it passes 10 MiB |
| `QUESTION_MAX_CONCURRENT` | Questions answered at once per API process (default 16). Past it, questions get `503` with `Retry-After`. Each account always has at most one question in flight; a waiting question holds no database connection |
| `DB_QUESTION_POOL_SIZE` | Database connections per API process reserved for asking questions, apart from the pool sign-in, upload, and readiness use. Default `5` (plus `DB_MAX_OVERFLOW`) |
| `QUESTION_SLOT_TTL_SECONDS` | After this long, an account's in-flight question is treated as abandoned (for example after a crash) and the account may ask again. Default `900` |
| `COOKIE_SECURE` | `false` on HTTP. Set `true` behind TLS |
| `PUBLIC_ORIGINS` | CSRF Origin allowlist. Default: `http://localhost:8080,http://localhost:3000` |
| `CORS_ORIGINS` | Leave empty (CORS off). Do not set `*` |

Production: set `PUBLIC_ORIGINS` to the TLS origin (e.g. `https://ragged.example`) and `COOKIE_SECURE=true`.

## Operator account

The server keys are granted to a user id, not to whoever holds the email. With `OPERATOR_ACCOUNT_EMAIL` set and the stack running:

```bash
docker compose exec api python -m app.bootstrap_operator
```

It prompts for a password, creates the account, and binds it. If an account with that address already exists (for example, one you registered before this step existed), the command refuses; re-run with `--adopt-existing` only if you are sure it is yours. That resets its password and ends its sessions.

## Dev overlay (optional)

Host webpack-dev-server on **:3000**, API published on **:8001** (host `:8000` is often taken):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
cd web && npm install && npm run dev
```

The SPA you dogfood is still nginx at **http://localhost:8080/** unless you are iterating on webpack.

## Tests

```bash
python3 -m venv api/.venv
source api/.venv/bin/activate
pip install -r api/requirements-dev.txt
pytest                 # unit
pytest -m uat          # Compose
pytest -m dogfood      # live walkthrough
cd web && npm test     # Jest
```

## Smoke (live chat key)

Requires a real OpenAI, xAI, or Anthropic key in the environment or `.env` for the **in-corpus answer**. Upload uses local embeddings. No mock mode. CI without a key should skip this script.

```bash
./scripts/smoke.sh
```

Hits health, register, thread, upload `api/tests/fixtures/sample.pdf`, an in-corpus query, and an out-of-corpus refusal.

## Docker and volumes

All app data lives in **named Docker volumes**, not in the git checkout. The same Compose file works on any machine with Docker; you do not depend on a host path like `./data/uploads`.

| Volume | Service mount | Contents |
| --- | --- | --- |
| `pgdata` | `db` → `/var/lib/postgresql/data` | Users, threads, chat, extracted text, embeddings |
| `uploads` | `api` → `/data/uploads` | Original PDFs/DOCX/TXT/RTF |

Compose names them with the project directory, usually `ragged_pgdata` and `ragged_uploads` (`docker volume ls`).

### Commands that keep data

These recreate **containers and images** only. Volumes stay.

```bash
docker compose up --build          # start or rebuild images, keep volumes
docker compose up -d --build       # same, detached
docker compose down                # stop and remove containers; keep volumes
docker compose restart             # restart containers
docker compose build --no-cache    # rebuild images; does not delete volumes
docker image prune                 # unused images only
docker system prune                # unused images/networks; volumes kept unless you pass --volumes
```

### Commands that delete papers and the database

```bash
docker compose down -v             # remove containers AND volumes
docker volume rm ragged_pgdata ragged_uploads
docker volume prune                # unused volumes
docker system prune --volumes      # includes unused volumes
```

Do not use `-v` / `--volumes` / `volume prune` if you want to keep chats and uploads.

### Backups

Nightly dump of both volumes:

```bash
docker compose exec -T db pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > ragged-$(date +%F).sql
docker compose exec -T api tar -C /data/uploads -czf - . > uploads-$(date +%F).tar.gz
```

Restore SQL with `docker compose exec -T db psql -U "$POSTGRES_USER" "$POSTGRES_DB" < ragged-YYYY-MM-DD.sql`. Restore uploads by unpacking the tarball into the `uploads` volume (for example `docker compose exec -T api tar -C /data/uploads -xzf - < uploads-YYYY-MM-DD.tar.gz`).

### TLS

Compose v1 is HTTP on `:8080`. Put Caddy, Traefik, or a cloud load balancer in front; then set `COOKIE_SECURE=true` and `PUBLIC_ORIGINS` to the `https://` origin.

## What this app does not do

Cross-thread search, chat-history vectorization, client-chosen model/temperature, OAuth, sharing, or Kubernetes.
