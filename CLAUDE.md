# Synthiq Voice

AI-powered voice agent platform for configuring and deploying custom voice agents with tool calling, multi-provider support, and transparent pricing tiers.

## Project Structure

```
voice-noob/
├── backend/                    # FastAPI Python backend
│   ├── app/
│   │   ├── api/               # API routes (agents, auth, crm, realtime, telephony, workspaces)
│   │   ├── core/              # Config, security, auth, rate limiting
│   │   ├── db/                # Database session, Redis client
│   │   ├── middleware/        # Request tracing, security headers
│   │   ├── models/            # SQLAlchemy models (user, agent, contact, appointment, workspace)
│   │   └── services/          # Business logic & integrations
│   │       └── tools/         # Voice agent tools (CRM, SMS, calendars)
│   ├── migrations/versions/   # Alembic database migrations
│   └── tests/                 # Backend tests (unit, integration, api)
├── frontend/                   # Next.js 15 React frontend
│   ├── src/
│   │   ├── app/dashboard/     # Dashboard pages (agents, crm, calls, settings, workspaces)
│   │   ├── app/embed/         # Embeddable voice widget
│   │   ├── components/ui/     # shadcn/ui components
│   │   ├── hooks/             # Custom React hooks
│   │   └── lib/api/           # API client functions
│   └── public/                # Static assets
└── docker-compose.yml         # PostgreSQL 17 + Redis 7
```

## Organization Rules

**Backend:**
- API routes → `app/api/`, one file per resource
- Business logic → `app/services/`, organized by domain
- Models → `app/models/`, one model per file
- Tools → `app/services/tools/`, one class per integration

**Frontend:**
- Pages → `src/app/dashboard/`, using Next.js App Router
- Components → `src/components/`, reusable UI elements
- Lib → `src/lib/`, utilities, types, API clients
- One component per file, co-locate related files

## Code Quality - Zero Tolerance

### Backend:
```bash
cd backend
uv sync --all-extras --frozen            # What CI installs. mypy needs the type
                                         # stubs in the extras: without them it
                                         # reports 30 errors that are not real
uv run ruff check app tests --fix        # Lint + auto-fix
uv run ruff format app tests             # Format
uv run mypy app                          # Type check (strict)
```

### Frontend:
```bash
cd frontend
npm run check                            # eslint + tsc + prettier
npm run lint:fix && npm run format       # Auto-fix
```

### Server Checks:
```bash
cd backend && uv run uvicorn app.main:app --reload   # Check runtime warnings
cd frontend && npm run dev                            # Check compilation warnings
```

**Fix ALL errors/warnings before continuing!**

## Agent Skills

`.claude/skills/` holds vendor-published reference skills, pinned by content hash
and source commit in `skills-lock.json`. Each was vetted before it was kept
(every SKILL.md, script and bundled config read; large rule sets such as the
Vercel, Supabase and Sentry references pattern-scanned); vendor files are never edited, so repo-specific caveats live here.

| Skill (source) | Covers | Caveat for this repo |
| --- | --- | --- |
| `telnyx-texml-python` (team-telnyx/ai) | TeXML applications, calls, conferences, streams | |
| `telnyx-voice-python` (team-telnyx/ai) | Call Control — the outbound path (`telnyx.Call.create`) | |
| `telnyx-voice-streaming-python` (team-telnyx/ai) | Media streaming, including the bidirectional stream parameters | |
| `telnyx-numbers-python` (team-telnyx/ai) | Number search and orders (`/number_orders`) | |
| `telnyx-numbers-config-python` (team-telnyx/ai) | Per-number configuration and webhooks | |
| `openai-docs` (openai/skills) | Current OpenAI API docs, model selection, upgrades | Codex-centric. Do not run `codex mcp add` or the `fetch-codex-manual` helper. Its bundled model table is stale and names `gpt-realtime-1.5`; ours live only in `OPENAI_REALTIME_MODEL_*` |
| `sentry-python-sdk` (getsentry/sentry-agent-skills) | `sentry_sdk` setup, tracing, logging, crons | Its quick-start sets `send_default_pii=True` and `traces_sample_rate=1.0`, and the AI-monitoring reference says to capture prompts. Our policy scrubs PII: keep `send_default_pii=False` and do not capture prompts or transcripts. Config is in `app/core/sentry.py` |
| `promql` (grafana/skills) | PromQL queries, `rate`, `histogram_quantile` | Grafana Cloud oriented; our metrics are `prometheus_client` in `app/monitoring/` |
| `prometheus-label-strategy` (grafana/skills) | Label design, cardinality | Same |
| `fastapi` (fastapi/fastapi) | FastAPI conventions, dependencies, SSE | It prefers SQLModel over SQLAlchemy, Asyncer, and FastAPI Cloud (`fastapi deploy`). We use SQLAlchemy 2.0 and deploy via our own compose; ignore those parts |
| `pydantic` (pydantic/skills) | Pydantic v2 modelling | |
| `supabase-postgres-best-practices` (supabase/agent-skills) | Postgres schema, indexes, RLS, locking | Plain Postgres 17 here, no Supabase. Skip the `auth.uid()` and `authenticated` role examples |
| `redis-core`, `redis-connections` (redis/agent-skills) | Data structures, key naming, pooling, pipelining, timeouts | |
| `vercel-react-best-practices` (vercel-labs/agent-skills) | React and Next.js performance rules | Largest skill (75 files, about 420 KB); `AGENTS.md` inside duplicates `rules/` |
| `twilio-voice-twiml` (twilio/ai) | TwiML verbs and webhooks | Twilio is optional here and the primary path is Telnyx TeXML. It says nothing about `X-Twilio-Signature` validation; always validate |
| `docker-compose-patterns` (docker/skills) | Compose service wiring, health checks | It insists on `compose.yaml` and tells you to `docker compose up`; our files are `docker-compose*.yml` and on this box we never run compose up. Its `verify-compose.sh` only runs `docker compose config --quiet` |
| `github-actions-hardening` (github/awesome-copilot) | Review-only checklist for workflow security | Its examples use bare `runs-on: ubuntu-latest`; copy what our existing workflows use |

Two vendor skills were vetted and removed, not installed: `shadcn` (shadcn-ui/ui),
because it runs `npx shadcn@latest` on load and pre-approves `npx shadcn@latest *`
including `add` from arbitrary registries; and `opentelemetry` (grafana/skills),
because it tells the agent to download and run a JVM agent jar and to
`sudo apt-get`/`brew` install tools, and is Grafana Cloud and Kubernetes oriented.

Install or update from the repo root, project level only, never `-g`:

```bash
DISABLE_TELEMETRY=1 npx skills add <owner/repo> --skill <name> --agent claude-code --copy -y
DISABLE_TELEMETRY=1 npx skills update -p -y      # refresh; re-run with --copy if it makes symlinks
```

`--copy` keeps real directories under `.claude/skills/` (no `.agents/` tree).
Vet every file a skill installs before committing it, then record what
changed in the PR.

Alongside them, `synthiq-voice-calls` is this project's own — the six silent
failures on the inbound call path, and how to reproduce a call locally without a
carrier — see `.claude/skills/synthiq-voice-calls/references/rehearsal.md`
and `.claude/skills/synthiq-voice-calls/scripts/signed_webhook.py`. Read it before
changing anything between the webhook and the audio, and before calling a
deployment ready.

Two things they are not. The Telnyx skills document the **REST APIs**, not the
TeXML markup verbs: the `<Stream bidirectionalMode="rtp">` attribute that
silences a call when it defaults to `mp3` is not in any of them, though the
equivalent Call Control enum is. And no vendor skill covers OpenAI Realtime
specifically (`openai-docs` is general API docs), which is where the session
shape that silenced the bridge came from. Skills shorten writing integration
code; they do not check that this codebase's own pieces agree with each other.

SMS is Twilio here, not Telnyx, so no messaging skill is installed.

## Key Commands

- `/update-app` - Update dependencies, fix deprecations
- `/check` - Run all quality checks, auto-fix issues
- `/commit` - Run checks, commit with AI message, push

## Tech Stack

**Voice & AI**: OpenAI Realtime (`gpt-realtime-2.1`, `gpt-realtime-2.1-mini` for premium-mini; names live only in `OPENAI_REALTIME_MODEL_*` in `backend/app/core/config.py`), speech-to-speech.
One engine — `telephony_ws.py` writes `engine="openai_realtime"` as a literal.
No cascaded STT/LLM/TTS pipeline exists; Deepgram and ElevenLabs are declared
dependencies whose clients are never constructed. Pipecat was removed in
`dd186f0` as an unused dependency — see `docs/COMPETITIVE_LANDSCAPE.md` before
reintroducing it
**Backend**: FastAPI, PostgreSQL 17, Redis 7, SQLAlchemy 2.0, Python 3.12+, uv
**Frontend**: Next.js 15, React 19, TypeScript 5.7, Tailwind, shadcn/ui
**Telephony**: Telnyx (primary), Twilio (optional)
