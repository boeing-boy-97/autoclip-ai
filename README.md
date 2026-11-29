# AutoClipper AI

Turn one authorized long-form video into multiple professionally edited vertical shorts — with real
video processing, a multimodal analysis pipeline, an independent quality-assurance stage, and official
YouTube publishing.

> **Status: implemented clipping workflow; production verification still required.** Authentication (opaque sessions, CSRF, rate limits),
> workspaces and roles, project state machine, source ingestion with real FFprobe validation,
> background analysis (Celery) with job control, clip generation and 9:16 rendering with burned-in
> captions all run today; publishing is designed but not implemented. See
> [`DEVELOPMENT_STATUS.md`](DEVELOPMENT_STATUS.md) for the per-phase detail, and
> [`CODE_REVIEW.md`](CODE_REVIEW.md) for the known gaps and their priority.

---

## Verify the current state yourself

```bash
./ops/scripts/phase0_verify.sh
```

This applies the schema to a real PostgreSQL instance, proves 16 integrity invariants, validates the
OpenAPI 3.1 contract, checks every config file and template, validates the Compose topology, asserts
`.env.example` parity with the settings model, runs the unit tests, and scans production code for fake
behaviour. It exits non-zero if anything fails.

Individual checks:

```bash
./ops/scripts/verify_schema.sh          # schema applies + invariants hold
python3 ops/scripts/validate_openapi.py # contract correctness
cd backend && python3 -m pytest tests/unit
```

---

## Quick start

```bash
./ops/scripts/dev_env.sh          # writes .env with generated SECRET_KEY / SECRET_ENCRYPTION_KEY / PASSWORD_PEPPER
docker compose up --build
```

`cp .env.example .env` is not enough: the settings model rejects placeholder secrets at boot, in
every environment, on purpose. The script generates the three values that cannot be defaulted.

Run the API without Docker:

```bash
cd backend
pip install -r requirements-dev.txt
alembic upgrade head
uvicorn app.main:app --reload            # http://localhost:8000/docs
celery -A app.worker.celery_app worker -Q media,transcribe,analyze -l INFO
celery -A app.worker.celery_app beat -l INFO   # runs the stuck-job sweeper
```

| Service | URL |
|---|---|
| Web app | http://localhost:3000 |
| API docs | http://localhost:8000/docs |
| API readiness | http://localhost:8000/api/v1/health/readyz |
| API health report | http://localhost:8000/api/v1/health |
| MinIO console | http://localhost:9001 |

The API refuses to boot on missing/invalid configuration and names the offending variable. Optional
integrations (YouTube, paid AI) are reported as **not configured** rather than faked.

---

## Product workflow (implemented and planned)

```
SUBMIT VIDEO → UNDERSTAND → FIND MOMENTS → RANK → GENERATE CLIPS → EDIT → CHECK QUALITY
             → PREPARE METADATA → PUBLISH → LEARN FROM PERFORMANCE
```

1. **Ingest & inspect** — FFprobe validation, SHA-256, duration/codec/stream facts persisted.
2. **Understand** — audio extraction, word-level ASR, scene detection, salience-sampled vision, then a
   chunked, schema-validated semantic analysis (never the whole video re-sent to a model).
3. **Discover moments** — the model proposes ideas; deterministic code snaps boundaries to real word
   onsets, enforces completeness, and scores on ten weighted criteria rolled into four displayed
   sub-scores. Overlap and semantic dedupe preserve diversity.
4. **Produce** — a declarative `RenderPlan` compiles to FFmpeg: subject-aware 9:16 reframing with crop
   smoothing, ASS captions from word timings, LUFS-normalised audio, 8 editing templates.
5. **Check quality** — a separate service re-inspects the *file*: technical (black/frozen frames, A/V
   sync, resolution), editorial, duplicate, and safety indicators. Bounded auto-repair fixes specific
   failures; anything unresolved goes to human review and is never publishable.
6. **Publish** — official YouTube OAuth + resumable upload, idempotent per (clip version, channel),
   persistent scheduler, quota-aware.
7. **Learn** — YouTube Analytics sync feeds measured performance back into selection, with sample-size
   caveats and no causal claims.

Steps 5–7 describe the target architecture, not completed capabilities. Current rendering uses a
center crop, not subject tracking. Rendered/restored clips remain `AWAITING_REVIEW` and are not
automatically publishable: independent QA, approval, publishing, and analytics are not implemented.
Authenticated preview and MP4 download work through the media route for local storage or S3.

Design details, including the state machine, data model invariants and failure-recovery model:
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## Principles the code follows

* **Real functionality before decoration.** No analytics cards without database rows behind them.
* **Accuracy before speed; context before arbitrary durations.** A 38-second complete idea beats a
  30-second clip that cuts off the conclusion.
* **Human approval when confidence is insufficient.** Auto-approval is off by default.
* **Fail loudly, recover cheaply.** Stages checkpoint, so a render failure never re-pays for analysis
  and a publish failure never regenerates video.
* **No fake integrations.** Unconfigured services report exactly which env vars are missing.
* **Authorized media only.** A rights declaration is required before ingestion; a YouTube URL is not a
  download grant. Copyright signals are risk indicators, never legal verdicts.
* **Virality is not promised.** Scores are labeled as estimates of content characteristics.
* **Diversity, not volume.** Near-duplicate clips are suppressed rather than shipped.

---

## Repository layout

```
backend/    FastAPI service + Celery workers (media/transcribe/analyze) + pipeline
frontend/   Next.js 15 App Router app: auth, dashboard, projects, jobs, clips
config/     scoring weights, analysis tuning, pricing, editing templates
docs/       architecture, diagrams, OpenAPI contract, logging/testing/security/runbook
ops/        verification and schema scripts
deploy/     PaaS blueprints (Render, Fly)
storage/    local dev media root (not for production)
```

Each half has its own README with the detail that does not belong here:

| README | Covers |
|---|---|
| **[backend/README.md](backend/README.md)** | Processes and queues, every env var, the state machine, data model, migrations, the 44 API operations, auth, testing, known limitations |
| **[frontend/README.md](frontend/README.md)** | The same-origin proxy and why it is not a rewrite, screens, CSRF-from-cookie, testing, accessibility |
| **[docs/DEPLOY.md](docs/DEPLOY.md)** | Deployed topology, `API_INTERNAL_URL`, the Vercel body cap |

---

## Services

Three processes, one codebase. The API accepts work; the workers do it. **Starting the API alone
means jobs queue and never run** — this is the most common way a local setup looks broken when it is
not.

| Process | Command | Job |
|---|---|---|
| API | `uvicorn app.main:app` | HTTP, auth, orchestration, signed media URLs |
| Worker | `celery -A app.worker.celery_app worker -Q media,transcribe,analyze` | The pipeline |
| Beat | `celery -A app.worker.celery_app beat` | Re-queues jobs stuck past `JOB_STUCK_AFTER_SECONDS` |

Queues are split by cost so a long transcription cannot starve a cheap media job:
`media` (FFmpeg and bookkeeping), `transcribe` (ASR, the only queue with a resident model) and
`analyze` (routes declared for visual/semantic analysis, **but nothing enqueues to it yet** — only
transcription and render are dispatched). There are two task names: `analysis.run` and
`analysis.sweep_stuck`.

## API at a glance

44 operations over 40 paths, OpenAPI 3.1. Served at `/docs` and `/openapi.json` when
`DOCS_ENABLED=true`; the committed contract [`docs/openapi-implemented.json`](docs/openapi-implemented.json)
is what CI validates, so it cannot drift from the code.

```
GET    /api/v1/health · /health/livez · /health/readyz · /templates
POST   /api/v1/auth/register · /login · /logout · /auth0/exchange
GET    /api/v1/auth/me · /auth0/config
GET    /api/v1/workspaces · /{ws}/dashboard
*      /api/v1/workspaces/{ws}/projects[/{id}]        list, create, read, update, delete
POST   /api/v1/workspaces/{ws}/projects/{id}/analyze · /generate-clips
GET    /api/v1/workspaces/{ws}/projects/{id}/stages · /transcript · /moments · /clips · /analysis
GET    /api/v1/workspaces/{ws}/projects/{id}/sources[/{sid}]      (upload is POST)
GET    /api/v1/workspaces/{ws}/jobs[/{id}]           POST …/cancel · …/retry
GET    /api/v1/workspaces/{ws}/clips/{id}[/captions|/media|/download|/render-plan|/versions]
POST   /api/v1/workspaces/{ws}/clips/{id}/render · /reject · /versions/{v}/restore
*      /api/v1/admin/stats · /admin/users[/{id}] · POST /admin/users/{id}/status
```

Errors are RFC 9457 `application/problem+json` with a stable `code` and a `trace_id` to quote in a
bug report. Branch on `code`, never on prose.

Authentication is opaque server-side sessions (the cookie holds an id, never a token) with CSRF
enforced on every mutation, plus optional Auth0 via Authorization Code Flow + PKCE. Details, and the
rule that owner checks live in the service layer rather than in handlers, are in
[backend/README.md](backend/README.md#authentication).

## Web app

Next.js 15 App Router, React 19, TypeScript strict, no UI framework. The browser calls same-origin
`/api/v1/*` only; a Route Handler forwards to `API_INTERNAL_URL` so the session cookie is first-party
and there is no CORS surface. That handler — not a `rewrites()` entry — is deliberate, and
[frontend/README.md](frontend/README.md) explains what breaks if it is changed back.

Screens: `/` landing · `/login` · `/register` · `/callback` · `/dashboard` · `/projects` ·
`/projects/[id]` · `/jobs` · `/clips/[id]`. When the API is unreachable the app says so and quotes the
error code instead of hanging or blaming the visitor's password.

## Requirements

Python 3.12 · Node 20 · PostgreSQL 17 (with `pgvector` optional) · Redis 7/8 · FFmpeg 6.1+
(`libx264`, `aac`, `loudnorm`, `subtitles`, `freezedetect`, `sidechaincompress`) · S3-compatible
storage for production.

## Documentation

| Document | Contents |
|---|---|
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | System design, data model, pipeline, queues, security |
| [diagrams](docs/diagrams/README.md) | Container view, state machine, render/QA loop, publish sequence |
| [openapi-implemented.json](docs/openapi-implemented.json) | 44-operation API contract (OpenAPI 3.1, validated in CI) |
| [backend/README.md](backend/README.md) · [frontend/README.md](frontend/README.md) | Service-level references |
| [TESTING.md](docs/TESTING.md) | Test layers, fixtures, coverage gates |
| [SECURITY.md](docs/SECURITY.md) | AuthN/Z, uploads, SSRF, secrets, compliance |
| [LOGGING.md](docs/LOGGING.md) | Log schema, redaction, metrics |
| [RUNBOOK.md](docs/RUNBOOK.md) | Deployment, scaling, incident response |
| [DEVELOPMENT_STATUS.md](DEVELOPMENT_STATUS.md) | Phase progress, verified results, limitations, next phase |
| [docs/DEPLOY.md](docs/DEPLOY.md) | Deploying to a PaaS (Render / Railway / Fly / Heroku) with workers |
| [CODE_REVIEW.md](CODE_REVIEW.md) | Known gaps, ranked by priority |

## Frontend development and quality checks

Use Node 22.12+ (or Node 20.19+). From the repository root:

```bash
npm ci --prefix frontend
API_INTERNAL_URL=http://127.0.0.1:8000 npm --prefix frontend run dev -- --hostname 0.0.0.0
npm --prefix frontend run lint && npm --prefix frontend run typecheck && npm --prefix frontend test
```

`API_INTERNAL_URL` is read per request by the proxy and needs no rebuild to change. Full detail —
the proxy contract, CSRF-from-cookie, screens and tests — is in [frontend/README.md](frontend/README.md).

Backend commands and the full configuration reference are in [backend/README.md](backend/README.md).

See [the engineering audit](docs/ENGINEERING_AUDIT.md) for implemented repairs, actual test
results, and outstanding production gates. The older status/review documents are historical.

## License

Proprietary. All rights reserved.
