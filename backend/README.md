# AutoClipper API — backend

FastAPI service plus Celery workers that turn a long recording into captioned vertical clips. This
document covers the service itself: what runs, how it is configured, and how to work on it.

For the system as a whole see the [root README](../README.md); for the deployed topology see
[`docs/DEPLOY.md`](../docs/DEPLOY.md).

---

## What runs

Five processes share one image — one HTTP server, three workers and beat:

| Process | Command | Role |
|---|---|---|
| API | `uvicorn app.main:app` | HTTP surface, auth, orchestration, signed media redirects |
| Worker — `media` | `celery ... -Q media` | FFprobe, audio extraction, rendering, bookkeeping |
| Worker — `transcribe` | `celery ... -Q transcribe` | Speech-to-text (the only queue with a resident model) |
| Worker — `analyze` | `celery ... -Q analyze` | Reserved for visual/semantic analysis; routed, but **nothing enqueues to it yet** |
| Beat | `celery ... beat` | Stuck-job sweeper only |

Queues are split by cost profile: a slow transcription cannot starve a cheap media job. Stages *are*
routed to `analyze` (`visual_analysis`, `semantic_analysis`, `moment_detection` in
`JobRepository.QUEUE_FOR_STAGE`), but no code path enqueues them yet — only `transcription` and
`render` are dispatched today. So running an `analyze` worker costs a process and receives no work.
`JobRepository.ACTIVE_QUEUES` clamps any unlisted queue to `media`, which is why adding a worker for
a queue with no route would create one that can never receive work.

Compose sets concurrency at `WORKER_CONCURRENCY_MEDIA=2`, `TRANSCRIBE=1`, `ANALYZE=4` and recycles
child processes (`--max-tasks-per-child`) because FFmpeg and Whisper accumulate memory across calls.
Transcription is deliberately single-threaded per worker: the model is resident, so a second task
would compete for the same memory rather than run faster. Scale by adding worker replicas.

There are exactly two task names:

| Task | Queue | Purpose |
|---|---|---|
| `analysis.run` | routed per stage | The pipeline; idempotent, guarded by a persisted job row |
| `analysis.sweep_stuck` | beat | Marks jobs stuck past `JOB_STUCK_AFTER_SECONDS` |

---

## Requirements

Python **3.12** · PostgreSQL **17** · Redis **7/8** · FFmpeg **6.1+**

FFmpeg must be built with `libx264`, `aac`, `loudnorm`, `subtitles`, `freezedetect` and
`sidechaincompress`. `preflight.check_environment()` verifies these at boot and `/health/readyz`
stays `503` until they are present — a missing FFmpeg is a warning at startup (so an API-only
deployment can boot) but a hard readiness failure.

`pgvector` is optional and only needed if you enable the embedding-backed analysis path.

---

## Run it

```bash
cd backend
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

# The API refuses to start without the three required secrets. Generate them:
../ops/scripts/dev_env.sh          # writes ../.env from .env.example

alembic upgrade head
uvicorn app.main:app --reload      # http://localhost:8000/docs
```

Workers are separate processes — the API will accept jobs and they will sit in `PENDING` until a
worker picks them up:

```bash
celery -A app.worker.celery_app worker -Q media,transcribe,analyze -l INFO
celery -A app.worker.celery_app beat -l INFO
```

Or bring up the whole stack, including Postgres, Redis, MinIO and the web app:

```bash
../ops/scripts/dev_env.sh
docker compose up --build          # from the repository root
```

### Why `cp .env.example .env` is not enough

The settings model rejects placeholder secrets in **every** environment. `dev_env.sh` generates the
three that cannot be defaulted: `SECRET_KEY`, `SECRET_ENCRYPTION_KEY`, `PASSWORD_PEPPER`. This is
deliberate — a deployment that boots with `changeme` is worse than one that refuses to boot.

---

## Configuration

Every field is declared in [`app/core/config.py`](app/core/config.py) and must appear in
`.env.example`; `ops/scripts/phase0_verify.sh` step 6 fails the build if the two drift apart.

### Required

| Variable | Notes |
|---|---|
| `SECRET_KEY` | Session signing. ≥32 chars. |
| `SECRET_ENCRYPTION_KEY` | Encrypts stored provider tokens (Fernet). Rotatable via `SECRET_ENCRYPTION_KEY_PREVIOUS_KEYS`. |
| `PASSWORD_PEPPER` | ≥16 chars, applied to every password hash. |
| `DATABASE_URL` | `postgresql+psycopg://…` |
| `REDIS_URL` | Broker and cache. |

### Storage

`STORAGE_BACKEND` is `local` or `s3`. Local writes under `LOCAL_STORAGE_ROOT` and is for development
only. `s3` requires `S3_BUCKET`, and `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` unless the instance
provides credentials some other way. `S3_FORCE_PATH_STYLE=true` is needed for MinIO and most
S3-compatible services. `S3_ENDPOINT_URL` is **required** when the backend is `s3`.

### Optional integrations — absent means *not configured*, never faked

| Integration | Variables | Effect when unset |
|---|---|---|
| AI analysis | `AI_PROVIDER`, `AI_API_KEY`, `AI_BASE_URL` | Pipeline cannot rank moments; the app reports the integration as missing |
| ASR (local) | `ASR_PROVIDER=local`, `ASR_MODEL`, `ASR_MODEL_DIR` | Weights download once into `ASR_MODEL_DIR` on first use |
| ASR (hosted) | `OPENAI_API_KEY` or `DEEPGRAM_API_KEY` | Falls back to local if `ASR_PROVIDER` says so |
| Auth0 | `AUTH_MODE=auth0`, `AUTH0_DOMAIN`, `AUTH0_CLIENT_ID`, `AUTH0_CLIENT_SECRET`, `AUTH0_AUDIENCE`, `AUTH0_CALLBACK_URL` | Password auth remains available (`allow_local`) unless disabled |
| YouTube publishing | `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET` | Publishing is **not implemented** regardless; the fields exist for the planned phase |

Startup logs an `integrations_not_configured` warning naming exactly which of these are absent, and
`GET /api/v1/health` reports the same set. Nothing pretends an integration works.

### Behaviour worth knowing

| Variable | Default | Why it matters |
|---|---|---|
| `MAX_UPLOAD_MB` | 4096 | Enforced before the bytes are read. |
| `RATE_LIMIT_*` | see config | Per-minute and per-hour buckets, keyed on client IP. |
| `SESSION_TTL_HOURS` | 168 | Opaque server-side sessions; the cookie holds an id, not a token. |
| `SESSION_COOKIE_SECURE` | `false` | **Must be `true` in production** — otherwise the cookie traverses plain HTTP. |
| `TRUSTED_HOSTS` | `*` | Tighten to your domains in production. |
| `JOB_STUCK_AFTER_SECONDS` | 900 | After this the sweeper re-queues or fails the job. |
| `MIN_FREE_DISK_GB` | 5.0 | Ingestion refuses to start below this. |
| `PROJECT_DEFAULT_BUDGET_USD` | 5.0 | Hard stop at `WORKSPACE_MONTHLY_BUDGET_USD` when `BUDGET_HARD_STOP=true`. |

---

## The workflow

```
CREATED → SOURCE_VALIDATION → INGESTING → MEDIA_INSPECTION → AUDIO_EXTRACTION
        → TRANSCRIPTION → VISUAL_ANALYSIS → SEMANTIC_ANALYSIS → MOMENT_DETECTION
        → CLIP_RANKING → CLIP_GENERATION → VIDEO_RENDERING → CAPTION_RENDERING
        → AUDIO_ENHANCEMENT → AWAITING_REVIEW
```

`AWAITING_REVIEW` is where the implemented pipeline ends. `APPROVED → PUBLISHING → PUBLISHED` is
described in the state machine and enforced by it, but **no route drives it yet**.

The machine is defined once in [`app/core/stage_graph.py`](app/core/stage_graph.py) and used by
Pydantic validation, the orchestrator, the API guard and the tests — so the journal, the guard and
the resume logic cannot disagree. Illegal transitions raise; `FAILED` and `CANCELLED` are absorbing
for automation (the single edge back to `MEDIA_INSPECTION` exists so an explicit retry is recorded
rather than silently re-running the pipeline).

### Resume and idempotency

Every stage checkpoints. A render failure does not re-pay for analysis. Each task is guarded by a
persisted job row and an input fingerprint, which is what makes redelivery safe under
`task_acks_late`.

---

## Data model

21 tables, created by two Alembic revisions (`0001_baseline`, `0002_auth0_identity`). The full DDL
and its integrity invariants live in [`docs/database/schema.sql`](../docs/database/schema.sql) and
[`verify_invariants.sql`](../docs/database/verify_invariants.sql); the authoritative Python models
are in [`app/db/models/__init__.py`](app/db/models/__init__.py).

| Group | Tables |
|---|---|
| Identity | `users`, `sessions`, `workspaces`, `workspace_members` |
| Content | `projects`, `project_stage_events`, `source_videos`, `transcripts`, `transcript_segments`, `speakers`, `scenes`, `video_analysis` |
| Selection | `candidate_moments`, `candidate_scores` |
| Output | `clips`, `clip_versions`, `media_assets` |
| Operations | `processing_jobs`, `notifications`, `usage_records`, `audit_logs` |

Notable constraints, all enforced in the database rather than only in code:

* A clip belongs to a project whose workspace matches — cross-workspace references are impossible.
* `workspace_members` has a single owner per workspace; role is a DB-level enum.
* `candidate_scores` is one row per moment per criterion version.
* `audit_logs` and `usage_records` are append-only.

### Migrations

```bash
alembic upgrade head                    # apply
alembic downgrade -1                    # one step back
python -m app.scripts.export_openapi    # after changing routes or docstrings
```

`alembic/env.py` resolves the URL from application settings, logs which database it is about to
change (password redacted), and lets an explicit `DATABASE_URL` override the `.env` file — the
former prevented a checked-out `.env` from silently pointing a "temporary" migration at production.

Editing an **already-applied** migration breaks downgrade. Reset a scratch database rather than
patching history.

---

## API

44 operations over 40 paths, OpenAPI 3.1, served at `/docs` and `/openapi.json` when
`DOCS_ENABLED=true`. The committed contract is
[`docs/openapi-implemented.json`](../docs/openapi-implemented.json) and is validated in CI.

| Area | Endpoints |
|---|---|
| Health | `/health`, `/health/livez`, `/health/readyz`, `/templates` |
| Auth | `register`, `login`, `logout`, `me`, `auth0/config`, `auth0/exchange` |
| Workspaces | `GET /workspaces`, `GET /workspaces/{id}/dashboard` |
| Projects | list/create/read/update/delete, `analyze`, `analysis`, `stages`, `transcript`, `moments`, `generate-clips`, `clips` |
| Sources | list/upload/read per project |
| Jobs | list, read, `cancel`, `retry` |
| Clips | read, `captions`, `media`, `download`, `render`, `render-plan`, `versions`, `reject`, `restore` |
| Admin | `stats`, `users`, `users/{id}`, `users/{id}/status` |

**Errors are RFC 9457 `application/problem+json`** with a stable `code`, a human `detail` and a
`trace_id`. The frontend parses `code`; anything that needs to branch on an error should do the same
rather than matching on prose.

## Authentication

Two modes, selected by `AUTH_MODE`:

* **local** (default) — email + password. Passwords are peppered and hashed with Argon2; only a
  digest of the CSRF token is stored. Sessions are opaque rows in `sessions`; the cookie carries an
  id, never a token. The CSRF token is published as the readable `ac_csrf` cookie and must be
  echoed in `X-CSRF-Token` on every mutating request.
* **auth0** — Authorization Code Flow with PKCE verified server-side; the provider token is
  exchanged once for an ordinary session cookie and never stored. See [`docs/AUTH0.md`](../docs/AUTH0.md).

Authorization is enforced in the service layer, not the route: a workspace role check that lived
only in a handler would be bypassable by the next handler someone writes. Platform-admin status
comes from `AUTH0_ADMIN_SUBS` or a server-side column — never from a token claim the client can
influence.

Media is served as a `307` to a short-lived signed URL when storage is S3, and streamed for local
storage. The frontend proxy passes redirects through rather than following them.

---

## Testing

```bash
pytest                    # everything
pytest -m unit            # fast, no external I/O
pytest -m integration     # needs postgres + redis + ffmpeg
pytest -m "not integration"
```

321 test functions across 17 files (9 unit modules, 8 integration). Markers are declared in
[`pytest.ini`](pytest.ini) with `--strict-markers`, so a typo'd marker fails rather than silently
deselecting.

Integration tests need a real PostgreSQL with `citext`, `pg_trgm` and `pgcrypto`, a real Redis and a
real FFmpeg. They are not mocked — the failures this project has actually had were in the seams
between services, which mocks hide.

Two ASR tests genuinely require HuggingFace reachability; they fail in a network-restricted sandbox
and are the only known red. Everything else passes with **366 passed / 2 failed / 63 skipped** on a
fully provisioned machine.

### Contract tests

`tests/unit/test_openapi_export.py` compares the generated spec against
`docs/openapi-implemented.json`. **Adding a route or editing a docstring breaks it** — regenerate:

```bash
python -m app.scripts.export_openapi
```

---

## Repository layout

```
app/
  main.py              app factory, lifespan, middleware, router mounting
  api/v1/              route modules: auth, projects, sources, analysis, jobs, clips, admin, system
  core/                config, stage_graph (state machine), preflight, logging, security, errors
  db/                  models, session/engine, repositories, migrations
  services/            business logic — see below
  worker/              Celery app, task routes, tasks, dispatch
  scripts/             export_openapi and operational entry points
tests/
  unit/                no external I/O
  integration/         real postgres/redis/ffmpeg
```

### Services

| Module | Responsibility |
|---|---|
| `auth.py` | Password hashing, sessions, workspace roles |
| `auth0.py` | OIDC discovery, JWKS caching, token verification, user provisioning |
| `ingest.py` | Upload validation, hashing, source rows |
| `media_probe.py` | FFprobe facts and validation rules |
| `transcription.py` | ASR backends and word-level timing |
| `analysis.py` | Chunked semantic analysis; never sends the whole video to a model |
| `visual.py` | Scene detection, salience-sampled frames |
| `scoring.py` | Deterministic boundary snapping and the ten weighted criteria |
| `clips.py` | Candidate assembly, dedupe, clip rows |
| `render.py` | `RenderPlan` → FFmpeg (9:16 reframe, ASS captions, LUFS normalisation) |
| `captions.py` | Word timings → ASS cues per template |
| `storage.py` | Local and S3 backends, signed URLs |

Business rules belong here, not in route handlers. That is what makes the owner check testable in
isolation and impossible for a new handler to skip.

---

## Operations

`GET /api/v1/health/readyz` is the readiness probe: it reports database, Redis, FFmpeg and storage.
A `503` names which dependency is unhealthy.

```json
{
  "event": "app.started",
  "integrations": {"auth0": false, "youtube": false, "ai_provider": false, "asr": true, "storage": true}
}
```

Logs are structured JSON (`LOG_FORMAT=json` in production). Secrets are redacted at the formatter,
so a credential cannot reach a log line by accident. See [`docs/LOGGING.md`](../docs/LOGGING.md).

Preflight runs at boot and distinguishes:

* **error** — refuses to start. Only for conditions where serving requests would be dishonest: an
  unwritable scratch directory, unusable storage.
* **warning** — starts, logs loudly, readiness reports the truth. FFmpeg is a warning so an
  API-only deployment can boot.

---

## Known limitations

These are real and should not be papered over:

* **Publishing is not implemented.** `APPROVED`/`PUBLISHED` exist in the state machine but no route
  drives them. The YouTube settings are present for the planned phase; nothing uploads.
* **Independent QA (quality check) is not implemented.** Rendered clips stay `AWAITING_REVIEW`.
* **Rendering uses a centre crop**, not subject tracking.
* **The `analyze` queue has routes but no producer.** Visual/semantic analysis and moment
  detection are defined and routed, but nothing enqueues them. `generate-clips` materialises clips
  from *selected candidate moments*, and those are only created by moment detection — so on a
  fresh project there is nothing to generate from until that gap is closed.
* **AI analysis needs a configured provider.** Without one, moment detection cannot run — the app
  says so rather than inventing moments.

See [`CODE_REVIEW.md`](../CODE_REVIEW.md) for the ranked list and
[`DEVELOPMENT_STATUS.md`](../DEVELOPMENT_STATUS.md) for per-phase detail.
