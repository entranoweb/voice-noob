# Synthiq Voice Platform - Coolify Deployment Guide

## Overview

- **Stack:** Next.js 15.5 + FastAPI + PostgreSQL 17 + Redis 7
- **Deployment:** Single docker-compose on Coolify (Azure Germany)
- **SSL:** Automatic via Coolify/Traefik

---

## Pre-Deployment Checklist

### 1. Coolify Server Ready
- [ ] Coolify installed on Azure VM (Germany region)
- [ ] `app.synthiqvoice.com` A record pointing to the server (the dashboard)
- [ ] `api.synthiqvoice.com` A record pointing to the server (the backend, and the
      host Telnyx dials — see Step 4)
- [ ] `synthiq.io` is the marketing site and is not involved here

### 2. GitHub Repo
- [ ] Code pushed to GitHub
- [ ] Repo connected to Coolify

### 3. API Keys Ready (add in dashboard after deploy)
- [ ] OpenAI API Key OR Azure OpenAI credentials
- [ ] Telnyx API Key + Phone Number purchased

---

## Step-by-Step Deployment

### Step 1: Push Code to GitHub

```bash
cd voice-noob
git add .
git commit -m "Production Docker setup"
git push origin main
```

### Step 2: Create Coolify Project

1. **Coolify Dashboard** → Projects → **+ New Project**
2. Name: `synthiq-voice`
3. Click **Create**

### Step 3: Add Docker Compose Resource

1. In your project → **+ Add Resource**
2. Select **Docker Compose**
3. Choose **GitHub** as source
4. Select your repository
5. **Docker Compose Location:** `docker-compose.prod.yml`
6. Click **Continue**

### Step 4: Configure Environment Variables

In Coolify's **Environment Variables** section, add:

```env
# Database (REQUIRED - change these!)
POSTGRES_USER=postgres
POSTGRES_PASSWORD=YourSecurePostgresPassword123!
# Whatever you put here wins: compose builds DATABASE_URL from it and passes
# that to the app explicitly, so the app's own default is never consulted. Pick
# a name on a fresh deployment and then leave it alone — pointing an existing
# deployment at a different name gives it an empty database in which every
# table looks missing.
POSTGRES_DB=synthiq_voice

# Redis (REQUIRED - change this!)
# No spaces, quotes or backslashes: Redis reads it from a config file, and the
# generator below produces a safe one. It is never on a command line.
REDIS_PASSWORD=YourSecureRedisPassword456!

# Security (REQUIRED - generate a new one!)
# Generate: python -c "import secrets; print(secrets.token_hex(32))"
SECRET_KEY=your_64_character_hex_string_here

# Encrypts stored customer credentials (REQUIRED - generate one, keep a copy off the server)
# Generate: python -c "import secrets,base64;print('k1:'+base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
CREDENTIAL_ENCRYPTION_KEYS=k1:your_base64_key_here

# Admin User (REQUIRED - change these!)
ADMIN_EMAIL=admin@synthiqvoice.com
ADMIN_PASSWORD=YourSecureAdminPassword789!
ADMIN_NAME=Admin

# The public origin of the BACKEND. Required for a phone call to work.
# The answer document builds the media stream URL from this, and the carrier
# dials it. Unset, it falls back to the request's own host, which behind
# Coolify's proxy is the container address Telnyx cannot reach: the call
# connects, the row lands, and the caller hears silence. See docs/HANDOFF.md
# section 7.2.
PUBLIC_URL=https://api.synthiqvoice.com

# Telnyx webhook signature verification. Optional here.
# A webhook is checked first against the public key of the workspace that owns
# the number or call (entered in the dashboard), then against this one. Set it
# only when every number runs on one platform-wide Telnyx account. With neither
# key the webhook is refused 403 and no call reaches an agent, whatever DEBUG
# says. The only way to accept an unsigned webhook is
# ALLOW_UNSIGNED_WEBHOOKS=true, which must never be set here.
TELNYX_PUBLIC_KEY=

# Only needed for outbound calls and buying numbers. Inbound does not use it.
TELNYX_API_KEY=your_telnyx_api_key

# Outbound calls only. They POST /texml/Accounts/{account_sid}/Calls, so Telnyx
# needs the UUID of the account that owns the API key (a different account is a
# 404) and the numeric id of the TeXML application the call runs under (the one
# the purchase flow creates, "voice-noob-inbound", or any TeXML application).
# Unset, an outbound dial is refused with the name of the missing setting.
TELNYX_ACCOUNT_SID=
TELNYX_TEXML_APPLICATION_ID=

# REQUIRED in production. It skips the startup checks on SECRET_KEY and
# CREDENTIAL_ENCRYPTION_KEYS.
DEBUG=false

# These three are read by docker-compose.prod.yml, not by the app directly.
# FRONTEND_URL becomes the backend's CORS_ORIGINS. BACKEND_URL and
# BACKEND_WS_URL are baked into the frontend at BUILD time as
# NEXT_PUBLIC_API_URL / NEXT_PUBLIC_WS_URL — changing them later needs a
# rebuild, not a restart. Setting CORS_ORIGINS directly does nothing: compose
# sets it explicitly from FRONTEND_URL and that wins.
FRONTEND_URL=https://app.synthiqvoice.com
BACKEND_URL=https://api.synthiqvoice.com
BACKEND_WS_URL=wss://api.synthiqvoice.com
```

Every one of these is passed into the backend container by
`docker-compose.prod.yml`. A variable set in Coolify that the compose file does
not list never reaches the app — which is why `SECRET_KEY`,
`CREDENTIAL_ENCRYPTION_KEYS` and `PUBLIC_URL` are declared required there: the
deploy fails with a message naming the missing variable rather than starting a
server that cannot take a call. `TELNYX_PUBLIC_KEY` is passed but not required,
since each workspace can hold its own.

#### Settings that changed behaviour in November 2026

Names and defaults are from `backend/app/core/config.py`.

| Setting | Default | What it does |
| --- | --- | --- |
| `SECRET_KEY` | none usable | Signs login tokens, call stream tokens and embedded widget sessions. The app refuses to start on an empty value or on any placeholder shipped in this repository, unless `DEBUG=true`. Every backend instance must share one value |
| `CREDENTIAL_ENCRYPTION_KEYS` | none | Encrypts the provider keys and integration credentials customers store. `<id>:<base64 32-byte key>`, comma separated: the first entry encrypts, every entry can decrypt. The app refuses to start without it unless `DEBUG=true`, and refuses a malformed value always. Every backend instance must share one value. Losing it loses every stored credential |
| `RETENTION_SWEEP_ENABLED` | `false` | Runs the sweep that deletes call data older than each account's retention period. Off unless set: an upgrade never starts deleting on its own. The first sweep after it is turned on is a rehearsal that only counts and logs what it would delete (`retention_sweep_would_delete`); deletion starts one interval later. An account that never set a period is not swept, and a period under 30 days is refused. Off, the compliance page reports retention as not in force |
| `RETENTION_SWEEP_INTERVAL_HOURS` | `24` | How often the sweep runs. One process at a time holds a Redis lock, so several workers do not sweep at once |
| `CALLER_AUDIO_DIR` | `./data/caller-audio` (`/app/data/caller-audio` in `docker-compose.prod.yml`) | Where the audio of caller test calls is stored: one WAV file per side of a call, in a folder per workspace, under names the server generates. **It must be a persistent volume.** The production compose file mounts the named volume `caller_audio` there. On Coolify keep that volume, or mount your own persistent storage at the same path; on the container's own disk the files are lost at each redeploy while the database still lists them, and the call page then reports the recording as gone. Back it up with the database: erasure and retention delete from it, but nothing else copies it |
| `CALLER_AUDIO_EXPIRY_INTERVAL_MINUTES` | `60` | How often expired call audio is deleted. Always on; also runs once at start-up. Minimum 1 |
| `CALLER_AUDIO_MAX_BYTES` | `67108864` (64 MB) | Largest single audio file accepted. A larger one is refused with 413 and nothing is stored. Only genuine WAV files are kept: the server checks the bytes, never the Content-Type |
| `PUBLIC_URL` | unset | The backend's public origin. Used for the media stream URL the carrier dials, for the webhook addresses given to carriers, and as the URL a Twilio signature is checked against. Required by the compose file |
| `ALLOW_UNSIGNED_WEBHOOKS` | `false` | `true` accepts carrier webhooks with no verified signature. For a local rehearsal with no carrier key only. It logs at critical on startup and on every webhook it admits, and the preflight fails on it |
| `FRONTEND_URL` | unset | Origin the embed snippet points other sites at. Falls back to the first CORS origin, then `PUBLIC_URL` |
| `EMBED_ALLOW_ANY_ORIGIN_WHEN_UNSET` | `false` | An agent with no allowed domains can be embedded by no other site. `true` restores the old meaning, every site, and logs a warning each time it is the reason a request was served |
| `EMBED_SESSION_MAX_SECONDS` | `900` | Longest an embedded session can run, and the lifetime of its signed token. The session is closed when it is reached |
| `EMBED_TOOLS_DEFAULT_ENABLED` | `false` | Whether embedded sessions may call tools when the agent does not say. The per-agent switch is `embed_settings.allow_tools`, set through the agent's embed settings API; the dashboard has no control for it yet |
| `TWILIO_AUTH_TOKEN` | unset | Fallback for Twilio signature checks. See below |
| `TELNYX_PUBLIC_KEY` | unset | Fallback for Telnyx signature checks, after the owning workspace's own key. See below |
| `RATE_LIMIT_STORAGE_URI` | unset | Where rate-limit counts are kept. Unset: Redis at `REDIS_URL`, so every worker shares one count. `memory://` counts per process, which is only right for a single process. While Redis is unreachable the same limits are counted per process until it returns |
| `TRUSTED_PROXY_IPS` | loopback only (`127.0.0.1,::1`) | Comma-separated addresses and CIDR networks of the reverse proxy in front of the backend, as the backend sees them. Only a request from one of these is believed about who the real client is (`X-Forwarded-For`); the rate limiter and the audit trail use that address. Unset, every client behind the proxy looks like the proxy and shares one rate-limit bucket. `*` trusts every sender and lets a client choose its own address: not a default, do not set it here. A malformed entry stops the backend starting. See "Client address behind the proxy" |
| `CALL_MAX_DURATION_S` | `1800` | Longest a phone call may run, in seconds. Past it the bridge ends the call and records `max_duration`. Replaces a fixed 300 s cap. The model provider's own limit is 60 minutes |
| `CALL_IDLE_TIMEOUT_S` | `120` | Seconds of no conversation (nobody speaking, no agent audio, no tool running) before the bridge ends the call and records `silence_timeout`. `0` turns it off |
| `CALL_TOOL_GRACE_S` | `10` | When a call ends while a tool is running, how long the tool may finish before it is cancelled |
| `CALL_DRAIN_TIMEOUT_S` | `600` | On SIGTERM, how long live calls may continue before they are cut (0 to 640). Sets gunicorn `graceful_timeout` to this + 40 s; compose `stop_grace_period` is a fixed 700 s |
| `SHUTDOWN_DRAIN_TIMEOUT` | `15` | On shutdown, seconds the worker waits for call-registry entries to clear, after the tool grace and the call saves |
| `LOG_LEVEL` | `INFO` (`DEBUG` when `DEBUG` is on) | Level of the application's log lines. Before this setting production logged `WARNING` and up, which dropped the call lifecycle (connected, registered, ended, saved); `INFO` restores it. Per-frame lines (every audio chunk) are `DEBUG`. Gunicorn's own log keeps `GUNICORN_LOG_LEVEL` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `50` / `50` | Database connections per backend worker (the values that were fixed in code before; now settable). See "Runtime settings" below for the budget |
| `POSTGRES_MAX_CONNECTIONS` | `850` | Postgres `max_connections` (compose passes it to the database container; restart it to apply). Postgres' own default is 100, which the old fixed pool could already exceed |
| `GUNICORN_WORKERS` | 2 x CPUs + 1, at most 8 | Backend worker processes. Multiplies the pool |
| `MAX_ACTIVE_CALLS_PER_WORKER` | `20` | Live calls a worker carries. The answering webhook counts live calls in the call registry against this x the worker count (`GUNICORN_WORKERS`, else `WEB_CONCURRENCY`, which gunicorn sets itself from the number it resolved; neither set means one worker, with a startup warning). Past it the caller hears "All our lines are busy, please call back shortly." and the call hangs up, with no call row. A media socket arriving at a worker already holding this many is closed (code 1013) and its row marked failed. `0` turns the cap off. Counted in `synthiq_calls_refused_total{provider,stage}` and the `call_refused_at_capacity` log line |
| `CALL_FAREWELL_TIMEOUT_S` / `TOOL_CALL_TIMEOUT_S` / `REALTIME_SESSION_READY_TIMEOUT_S` | `8` / `15` / `5` | Seconds the agent's goodbye may play before the call is ended, one tool call may run, and the Realtime session may take to open. Passed through by compose, so settable from the deploy console |
| `CALL_REGISTRY_TTL` / `CALL_REGISTRY_HEARTBEAT_S` | `90` / `30` | A live call's registry entry is refreshed every 30 s by its bridge and expires 90 s after the last refresh, so a crashed worker's calls stop counting toward the cap within 90 s (was a fixed 30 minutes). Keep the interval well under the TTL |
| `CALL_ADMISSION_COUNT_TIMEOUT_S` | `1.5` | How long the webhook waits for the registry count. On a timeout the call is admitted and `call_admission_count_timeout` is logged |
| `GUNICORN_MAX_REQUESTS` / `GUNICORN_MAX_REQUESTS_JITTER` | `0` / `1000` | Recycle a worker after this many requests (plus a random 0 to jitter). `0` never recycles; gunicorn documents `max_requests = 0` as "automatic worker restarts are disabled" and then ignores the jitter. Was a fixed 10000, which restarted a worker, and ended every live call on it, after about that many requests |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.1` | Fraction of requests traced by Sentry, 0 to 1 (was 1.0). Errors are always reported. Reports never carry request bodies, cookies, query strings, local variables, the user's address or any header outside a short allowlist (so no `Authorization`, `Cookie`, `X-Twilio-Signature` or `telnyx-signature-ed25519`), and phone numbers and emails in what remains are masked |

**Deploy drain.** On SIGTERM (a deploy, `docker stop`) a worker stops taking new calls and lets the live ones finish, for up to `CALL_DRAIN_TIMEOUT_S` (default `600`, 10 minutes; a call that is still going at the cap is cut, logged as `drain_calls_cut` and counted in `synthiq_drain_calls_cut_total`). While draining:

- the answering webhook refuses a new call with a spoken "We are unable to take your call right now. Please call back in a few minutes." and a hangup (HTTP 200 and a TeXML document, the same shape as the at-capacity refusal; it is counted as `synthiq_calls_refused_total{stage="draining"}`), and an outbound dial through the API gets 503 with `Retry-After`;
- a call the carrier already answered before the SIGTERM may still open its media socket;
- `GET /health/ready` returns 503 `{"status":"not_ready","reason":"draining"}`; `GET /health` (liveness) stays 200 so the container is not killed for draining;
- the campaign worker starts no new dial;
- a log line `drain_waiting` every 30 s gives the live call count, and `synthiq_draining` / `synthiq_drain_active_calls` expose it;
- a second SIGTERM skips the wait and shuts down at once.

**Trade-off: how your platform deploys decides what callers hear.** If the platform starts the new container before it stops the old one (a rolling or blue-green deploy), the new container takes new calls while the old one drains, and callers notice nothing. If it stops the old container first and only then starts the new one, there is nothing to take new calls: every new inbound call is refused with the drain message for as long as the old container drains, up to `CALL_DRAIN_TIMEOUT_S` (10 minutes by default). So a deploy that starts while a call is live can mean up to that long of refused inbound calls (and a new container that starts only afterwards). Which one you get is the platform's behaviour, which this repository cannot see, and it has not been verified for Coolify here. Check it by watching one deploy with no calls live: from a second terminal run `docker ps --filter name=backend` repeatedly during the deploy, and see whether two backend containers are up at once (rolling: the new one takes calls) or the old one is the only one up until it exits (stop-then-start). Check Coolify's own deployment settings for the resource too, but trust what you see. Until you know, the safe choice for a busy line is a short `CALL_DRAIN_TIMEOUT_S`.

**Skipping the drain for an urgent deploy.** Set `CALL_DRAIN_TIMEOUT_S=0`. With `0` the worker does not wait: SIGTERM closes live calls at once (the behaviour before the drain existed) and the drain refusal is never switched on, so there is no window of refused calls and a call live on the old container is cut. This is covered by `test_a_zero_drain_is_todays_behaviour_and_exits_at_once`. The value is read when a container starts, so it governs the container it is set on: setting it and deploying makes the new container skip the drain at the deploy after, not the old one that is stopping now. For a deploy that must not wait right now, with the old container still running the default, stop that container yourself first (`docker stop -t 0 <old backend container>`, which cuts its live calls), then deploy. Neither route has been run against Coolify.

Point the proxy or load balancer health check (Traefik / Coolify) at `/health/ready`, so a draining instance leaves rotation. Browser embed and realtime sessions are not tracked by the drain; they end with the worker.

Time budget. After the drain a worker has 40 s (`SHUTDOWN_BUDGET_S`) for, in order, `CALL_TOOL_GRACE_S`, about 5 s of database writes that save each call, and `SHUTDOWN_DRAIN_TIMEOUT`. gunicorn's `graceful_timeout` is `CALL_DRAIN_TIMEOUT_S + 40` (640 s at the default), and the container's `stop_grace_period` is 700 s, which is above the largest allowed `graceful_timeout`. The app refuses to boot if `CALL_TOOL_GRACE_S + 5 + SHUTDOWN_DRAIN_TIMEOUT` is more than 40, or if `CALL_DRAIN_TIMEOUT_S` is outside 0 to 640 (`0` means no waiting: live calls are cut at SIGTERM, the old behaviour). A worker killed mid-save loses the call record without any error, which is why this is refused at boot instead. A deploy now takes up to 10 minutes longer when calls are live; **Coolify must honour `stop_grace_period`** (or its own stop timeout must be at least 700 s), otherwise it kills the container early and the drain is cut short.

### Runtime settings

**Database connections.** Every gunicorn worker opens its own pool, so the most connections the backend can hold is `GUNICORN_WORKERS x (DB_POOL_SIZE + DB_MAX_OVERFLOW)`. The defaults are the old fixed values, 50 + 50 per worker, with at most 8 workers: 800, so compose starts Postgres with `POSTGRES_MAX_CONNECTIONS` 850 (the old setup let the backend ask for more than Postgres' default 100, so calls were really capped by Postgres). Connections open lazily, so an idle backend does not hold them. `POSTGRES_MAX_CONNECTIONS` is an upper bound, not a reservation: each open connection is a Postgres backend process (several MB while in use) and the limit also sizes some shared memory, so size it for the host rather than copying 850; if the host is small, lower `GUNICORN_WORKERS` or the pool instead. Keep the product at least 20 below the Postgres limit, for migrations, `db_backup.py` and an operator's `psql`; a test checks the compose defaults. A phone call holds one connection for its whole length (audit L4), so `DB_POOL_SIZE + DB_MAX_OVERFLOW` is roughly how many calls one worker can carry, and a call arriving at a full pool waits 5 s and then fails. Lowering the pool lowers that capacity; lower it only after L4 is fixed, and change `POSTGRES_MAX_CONNECTIONS` with it.

**Worker recycling.** `GUNICORN_MAX_REQUESTS` is `0` (off). A phone call is one long WebSocket request, so a recycle ends every call the worker carries: the worker stops, closes each bridge with the restart code, and saves the calls, bounded by the same 40 s budget as a deploy. The shutdown path also raises the shared "shutting down" flag in Redis, which makes every worker refuse new calls until the drain ends. Turn recycling on only to work around a measured memory leak, and expect it to cost calls.

Three things follow that are not settings.

- **Redis is part of the call path.** Each call's stream token is claimed in
  Redis so it can be used once. While Redis is unreachable every carrier media
  stream is refused, by design: the log line is
  `stream_token_claim_store_unavailable`, and a replayed token logs as
  `replayed`. All backend instances must share one Redis.
- **Redis must be 7.0 or newer.** The embed widget's key limiter counts with
  `EXPIRE ... NX`, which older Redis lacks. The backend reads `INFO server` at
  start-up and **refuses to start** on anything older, with a message naming the
  7.0 requirement; `make preflight` reports the same. (A Redis that cannot be
  reached at start-up already refuses to start; that is unchanged.) If Redis
  becomes unreachable while running, every embed key request fails closed with
  503 (`embed_key_limit_store_unavailable` in the log) and no key is minted.
- **Embed key limits.** `EMBED_KEY_TTL_SECONDS` (60) is how long the key OpenAI
  issues to a widget can start a session; the signed-in dashboard's is
  `REALTIME_DASHBOARD_KEY_TTL_SECONDS` (300). `EMBED_KEYS_PER_AGENT_PER_HOUR`
  (30) caps keys per agent per clock hour, and `EMBED_KEYS_PER_IP_PER_AGENT_PER_HOUR`
  (10) caps what one visitor may take of that. A visitor is the client address
  as the rate limiter sees it: the socket peer, or behind a reverse proxy the
  right-most `X-Forwarded-For` entry not in `TRUSTED_PROXY_IPS`; it is hashed
  before it is stored or logged. An office or mobile carrier behind one address
  shares the 10, so raise it for a site whose visitors arrive that way. A visitor
  over either limit sees "This voice assistant is busy right now. Please try
  again shortly." with a `Retry-After` header, and the log carries
  `embed_key_hourly_limit_reached` with `agent_id`, `scope` (`agent` or `ip`),
  `limit` and a `client_hash`: when that line appears for an agent, raise the limit.
- **Twilio webhooks are verified per workspace.** The signature is checked
  against the Twilio auth token of the workspace that owns the number, agent or
  call the webhook is about (Settings > Workspace API Keys), then against the
  global `TWILIO_AUTH_TOKEN` if one is set. With neither, the webhook is
  refused 403. Telnyx works the same way: the owning workspace's public key
  first, then the global `TELNYX_PUBLIC_KEY` if one is set.
- **Deploy the frontend with the backend.** The widget page must send the
  signed session the backend now requires; an older page gets no tools and no
  transcript.
- **Caller transcription model for browser and embed sessions.**
  `OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL` (default
  `gpt-transcribe`, the value these sessions already sent; empty: no caller
  transcript) is used for every session
  the browser connects to over WebRTC: the dashboard test page, the embed widget
  and `/api/v1/realtime/calls`. The phone bridge (WebSocket) keeps
  `OPENAI_REALTIME_INPUT_TRANSCRIPTION_MODEL` (default `gpt-transcribe`, which
  OpenAI documents for Realtime sessions over WebSocket only). **Neither value
  has been verified against a live session.** OpenAI's guide says
  `gpt-transcribe`'s committed-turn workflow requires a WebSocket connection, and
  that `gpt-live-transcribe` (the model its browser transcription example uses,
  in a transcription-only session) does not support `server_vad`, which these
  conversation sessions set. The API reference lists both, and `gpt-4o-transcribe`
  among others, as valid values without a transport note. Check the test page
  with a real key after a deploy: a caller transcript should appear. If the test page or widget
  fails to start after a deploy, the backend log carries `openai_token_error`
  with the provider's own message. To switch, set the one variable to another
  transcription model (or empty for none) and redeploy; nothing else changes.

### Credential encryption key

Provider keys and integration credentials are stored encrypted. Three things an
operator needs to know:

- **First deploy with this version.** Set `CREDENTIAL_ENCRYPTION_KEYS` before
  deploying. The migration then encrypts every credential already stored. Check
  with `uv run python scripts/rotate_credential_keys.py --check` from `backend/`;
  it lists how many stored values sit under each key and should show none as
  `plain`.
- **Rotating the key.** Put a new key first and keep the old one behind it
  (`k2:<new>,k1:<old>`), restart, run `scripts/rotate_credential_keys.py`, and
  only when it reports nothing left under `k1` remove `k1` and restart again.
  Removing a key while rows still name it makes those credentials unreadable.
- **Backups.** A database backup is useless for credentials without this key,
  and the key is useless without the backup. Store them apart.

The audit trail (`audit_events`) and the record of each export, erasure and
retention sweep (`compliance_runs`) are created by the same migration. Audit
events are also written to the log as JSON lines with `"logger": "audit"`,
whatever the application's log level.

`docker-compose.prod.yml` passes the backend every setting in the table above,
including `ALLOW_UNSIGNED_WEBHOOKS`, the three `EMBED_*` settings, the `TWILIO_*`
pair and `RATE_LIMIT_STORAGE_URI`. A setting that is not in the backend's
`environment:` block there keeps its default whatever is set in Coolify.

Migrations run themselves. `docker-entrypoint.sh` waits for Postgres and Redis,
runs `alembic upgrade head`, then starts gunicorn — there is no manual migration
step.

**The OpenAI key does not go here.** The call path reads it from the agent's
**workspace**, not the environment — Settings > Workspace API Keys in the
dashboard, after the first login. There is no fallback: a workspace without a
key raises "API key not configured for this workspace" the moment the caller is
connected. `make preflight` checks the workspace key, not the environment one,
for this reason.

```

### Step 5: Cloudflare DNS

Two A records to the server's IP:

| Record | Proxy | Why |
| --- | --- | --- |
| `app.synthiqvoice.com` | **Proxied** (orange) | Ordinary web traffic. Cloudflare's cache and WAF are worth having in front of the dashboard |
| `api.synthiqvoice.com` | **DNS only** (grey) | Telnyx posts webhooks here and opens the media stream here. Proxying it puts Cloudflare's edge between the carrier and the audio: it adds a hop to `time_to_first_audio`, which is one of the metrics this platform measures, and Free and Pro plans close a WebSocket after 100 seconds idle |

Set SSL/TLS mode to **Full (strict)** for the zone. Flexible would have
Cloudflare talk plain HTTP to the origin, which breaks the `app` → `api`
requests the dashboard makes.

Leave `api` grey while Coolify issues certificates in the next step: the
Let's Encrypt HTTP-01 challenge is answered by Traefik on the origin, and a
proxied record can intercept it. `app` can be turned orange once its certificate
is issued.

Grey-clouding `api` exposes the server's IP for that hostname. If that matters
later, restrict port 443 on the host firewall to Telnyx's published IP ranges
rather than putting the proxy back in front of the audio.

### Step 6: Configure Domains in Coolify

For each service that needs external access:

**Backend Service:**
1. Click on `backend` service
2. Go to **Domains** tab
3. Add: `api.synthiqvoice.com`
4. Port: `8000`
5. Enable **HTTPS** (Let's Encrypt)

**Frontend Service:**
1. Click on `frontend` service
2. Go to **Domains** tab
3. Add: `app.synthiqvoice.com`
4. Port: `3000`
5. Enable **HTTPS** (Let's Encrypt)

### Step 7: Deploy

1. Click **Deploy** button
2. Wait for build (~5-10 minutes first time)
3. Check logs for any errors

### Step 8: Verify Deployment

```bash
# Check backend health
curl https://api.synthiqvoice.com/health

# Should return: {"status": "healthy", ...}
```

Visit `https://app.synthiqvoice.com` - you should see the login page.

### Step 9: Wire the phone number, then preflight before dialling

1. Log in, and add the OpenAI key under **Settings > Workspace API Keys**. The
   call path reads it from there, not from the environment.
2. Create an agent with `phone_number_id` set to the number in E.164
   (`+15551234567`) and **is_active** on. An inactive agent closes the media
   stream with 4003.
3. In Telnyx, point the number at a **TeXML application** — not Call Control —
   with the voice webhook at `https://api.synthiqvoice.com/webhooks/telnyx/voice`
   and the status callback at `https://api.synthiqvoice.com/webhooks/telnyx/status`.
   Only TeXML consumes the document the webhook returns; on Call Control the
   document is ignored and the call goes nowhere.
4. Run the preflight from somewhere that can reach the database and Redis:

   ```bash
   make preflight ARGS="--url https://api.synthiqvoice.com"
   ```

   It checks the credentials, `PUBLIC_URL`, the migration head, Redis, the
   agent's number, the workspace OpenAI key, the public host, and then opens a
   real websocket to the media stream URL. It places no call and writes no row.
   Exit status is 0 only when every check passed. A `warn` is a judgement call;
   a `FAIL` is not.
5. Dial the number. Then check, in order: a `call_records` row with that
   `CallSid`; `turns` on it non-null; `GET /api/v1/calls/{id}/metrics` reporting
   a measured `time_to_first_audio`. `transcription_accuracy: null` is correct —
   a human caller has no script to score against.

`docs/HANDOFF.md` section 7 has the full version, including what each failure means.

---

## Post-Deployment Setup

### 1. Login & Initial Setup

1. Go to `https://app.synthiqvoice.com`
2. Login with your admin credentials
3. **Create a Workspace** (required for multi-tenant isolation)

### 2. Add API Keys

Go to **Settings** → **Workspace API Keys**:

**For OpenAI (Direct):**
- OpenAI API Key: `sk-...`
- Provider: OpenAI

**For Azure OpenAI:**
- Provider: Azure
- Azure Endpoint: `https://your-resource.openai.azure.com/`
- Azure API Key: `your-azure-key`
- Deployment Name: `gpt-4o-realtime` (or your deployment)

**For Telnyx:**
- Telnyx API Key: `KEY...`
- Telnyx Public Key: (optional, for webhook verification)

### 3. Configure Telnyx Webhooks

In **Telnyx Portal** → Your Phone Number → **Voice Settings**:

| Setting | Value |
|---------|-------|
| Connection Type | Webhook |
| Webhook URL | `https://api.synthiqvoice.com/webhooks/telnyx/voice` |
| Failover URL | (leave empty) |

For **TeXML Applications** (if using):
- Answer URL: `https://api.synthiqvoice.com/webhooks/telnyx/voice`
- Status URL: `https://api.synthiqvoice.com/webhooks/telnyx/status`

### 4. Create Your First Agent

1. **Dashboard** → **Agents** → **Create Agent**
2. Fill in:
   - Name: `Demo Agent`
   - System Prompt: Your agent's personality/instructions
   - Voice: Select a voice
   - Language: Select language
3. **Assign Phone Number** to the agent
4. Save

### 5. Test End-to-End

**Inbound Call Test:**
1. Call your Telnyx phone number
2. Agent should answer and respond

**Outbound Call Test:**

Telnyx's dial response carries no call id, so an outbound call's `call_records`
row starts with a NULL `provider_call_id` and takes the carrier's `CallSid`
from the first webhook (answer or status) that comes back with the row's signed
`call_ref`. A row still empty after the call was answered means Telnyx never
reached the webhook. Requires `TELNYX_ACCOUNT_SID` and `TELNYX_TEXML_APPLICATION_ID`.

1. Dashboard → **Make Call** button
2. Enter a phone number
3. Select your agent
4. Click Call

---

## Client address behind the proxy

The backend runs under `gunicorn` with `uvicorn_worker.UvicornWorker`
(`backend/gunicorn.conf.py`). The worker hands gunicorn's `forwarded_allow_ips`
to uvicorn's `ProxyHeadersMiddleware`, which replaces the client address with the
right-most `X-Forwarded-For` entry that is not itself a trusted proxy, but only
when the connecting peer is trusted. The rate limiter, the audit trail
(`audit_events.ip_address`) and the request log all read that one resolved
address, so they agree.

Out of the box only loopback is trusted. Behind Coolify's Traefik the peer is
the proxy's address on a Docker network, so nothing it says is believed and
**every client shares one rate-limit bucket** (and every audit row carries the
proxy's address). To fix that, set `TRUSTED_PROXY_IPS` in Coolify to the
proxy's address or network as the backend sees it:

```bash
# On the server: the network the proxy and the backend share, and its range.
docker network inspect coolify --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'
# e.g. TRUSTED_PROXY_IPS=10.0.1.0/24   (the narrowest range that holds the proxy)
```

Redeploy, then check: open the dashboard from a known address and look at the
newest `audit_events.ip_address` (a login writes one), or the `client_ip` of
the request log line. It should be your address, not the proxy's. Sending your
own `X-Forwarded-For: 203.0.113.9` must not change it.

Rules of thumb: trust the narrowest range that holds your proxy, never `*`
(any client could then pick its own address, and so its own rate-limit bucket,
and write any address into the audit trail), and if another proxy is added in
front of Traefik (for instance Cloudflare in front of `api`) its addresses must
also be listed, or the address that is recorded is that proxy's. gunicorn's own
`FORWARDED_ALLOW_IPS` variable is not read; use this setting.

Two limits. The setting is read by `backend/gunicorn.conf.py`, which is what the
container runs. Starting the app another way (plain
`uvicorn app.main:app`, or `python app/main.py`, `main.py` at the bottom) does
not read it and uses uvicorn's own default, which trusts loopback only. And
whatever the setting says, the address stored in `audit_events.ip_address` and
in consent records is validated first: a value that is not an IP address (under
`*` a client can send anything) is stored as the text `invalid`, never raised on
and never written as client-chosen text.

## Database backup and restore

Postgres holds everything customers entered, the audit trail and the encrypted
credentials. One local Docker volume (`postgres_data`) is all there is by
default, and nothing schedules a backup: **you** decide when, and copy the
result off the server.

`backend/scripts/db_backup.py` does three things (`backup`, `restore-check`, `restore`). It reads the connection from
the environment only (`DATABASE_URL`, which the backend container already has,
or the libpq variables `PGHOST`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`); the
password never appears on a command line or in output.

```bash
# Back up. From the server, inside the backend container:
docker compose -f docker-compose.prod.yml exec backend python scripts/db_backup.py backup --keep 14
# -> /app/data/backups/synthiq-<database>-<UTC timestamp>.dump  (mode 0600)
```

It writes a `pg_dump` custom-format file, checks it (non-empty, readable by
`pg_restore --list`, taken from the database that was asked for, contains tables
including `alembic_version`, and the database has rows besides the one in
`alembic_version`), and only then renames it into place and deletes all but the newest `--keep` dumps of that
database. With `--keep-days N` it instead deletes every dump older than N days (the newest is always kept, however old). A migrated but empty database is refused (the usual cause is pointing
at the wrong database); `--allow-empty` keeps it anyway. Two backups started at
once each write their own temporary file; the one that finds its final name
taken fails and removes only its own. Any failure, including an empty dump, exits non-zero and leaves no
half-written file; a failed backup deletes nothing. The directory is the
`db_backups` volume. **Copy the dump off the server** (and keep it apart from
`CREDENTIAL_ENCRYPTION_KEYS`: stored credentials are unreadable without that
key, and the key without the dump is worthless):

```bash
docker cp "$(docker compose -f docker-compose.prod.yml ps -q backend)":/app/data/backups/. ./backups/
```

**Check a backup restores.** A backup that has never been restored is a hope.
Straight after taking one:

```bash
docker compose -f docker-compose.prod.yml exec backend \
  python scripts/db_backup.py restore-check /app/data/backups/<file>.dump
```

This restores the dump into a throwaway database on the same server (the
database user needs `CREATEDB`; the throwaway is dropped afterwards, whatever
happened), then compares it with the live database: the alembic revision and the
row count of every table. It exits 0 only when both match, 1 on a difference,
2 on any other failure. Rows written after the dump make counts differ; run it
straight after the backup, or add `--allow-drift` to accept row-count differences
(the revision must still match). It also refuses a dump taken from a database of
another name than the live one, and a dump with no rows besides `alembic_version`
(even with `--allow-drift`; `--allow-empty` overrides, for a database that was
empty on purpose): an empty restore must never read as a pass.

**To restore for real** (after loss), with the application stopped, onto a Postgres of the same major version or newer:

```bash
docker compose -f docker-compose.prod.yml exec backend \
  python scripts/db_backup.py restore /app/data/backups/<file>.dump --into <database>
```

`restore` creates `<database>` if it does not exist (the user needs `CREATEDB`), or uses an existing one that has no tables. It refuses a database that already holds tables: it never restores over data, so drop a damaged database yourself first, deliberately. It runs `pg_restore --no-owner --no-privileges --exit-on-error`, drops the database it created if the restore fails, and then reports the alembic revision, table count and row count it found; it exits 2 if the restored copy has no rows besides `alembic_version` (`--allow-empty` overrides). Start the application against the restored database; `alembic upgrade head` at start-up applies any newer migration. The Postgres client tools must be the same major version as the server or newer (the backend image installs the Debian package, which is 17 on the current base image): an older `pg_dump` refuses a newer server.

**Off-box copy (upload hook).** The script ships no uploader and no destination. If `BACKUP_UPLOAD_HOOK` is set, it is run after the dump is verified, with the dump's path as its last argument (also `BACKUP_FILE`; `BACKUP_DATABASE` names the database; the database password is not passed to it). Write the hook yourself, for example a small shell script that calls your storage tool, and have it exit non-zero on any failure. A hook that exits non-zero, is missing, or runs longer than `BACKUP_UPLOAD_TIMEOUT_S` (default 1800) makes the backup exit 2 and prunes nothing. A zero exit is all the script can know: it prints "upload hook exited 0", not "uploaded", so check the destination during the drill.

**Schedule.** Nothing is scheduled for you. Example host cron, daily at 02:30 (set the variables in the crontab or an env file, not in the repo):

```cron
30 2 * * * cd /srv/synthiq && docker compose -f docker-compose.prod.yml exec -T -e BACKUP_UPLOAD_HOOK=/app/data/hooks/offsite-copy backend python scripts/db_backup.py backup --keep-days 14 >> /var/log/synthiq-backup.log 2>&1
```

A systemd timer works the same way: a oneshot service running that command, and a timer with `OnCalendar=*-*-* 02:30:00` and `Persistent=true`. Alert on the job's non-zero exit (cron mail, `OnFailure=` on the unit, or Coolify's scheduled-task failure notice); no metric covers backups.

**Restore drill.** Do this once after setting up, and then every quarter. A backup you have not restored is a hope.

1. Take a backup and note the file name. Fetch it from the off-box destination, not from the server, so the hook is tested too.
2. On a scratch Postgres (never the production database; a throwaway container is enough: `docker run --rm -d -p 127.0.0.1::5432 -e POSTGRES_PASSWORD=<scratch> postgres:17`), set `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD` to it and run `python scripts/db_backup.py restore <file> --into drill`.
3. Confirm the printed revision matches `alembic current` on production and that the row counts are plausible; query a few recent rows you know.
4. Record the date and the time it took. Remove the scratch database.

The same command run with the production server's connection and a fresh `--into` name is the real recovery; the drill proves you can.

Not in the dump: the Redis volume (rate-limit counts and single-use stream
tokens; nothing to restore) and the `caller_audio` volume (call audio files).
Back up the audio volume alongside the database.

To run it on a schedule, use the host's cron, a systemd timer or a Coolify scheduled task (see "Schedule" above).

## Monitoring and alerts

`ops/monitoring/synthiq-alerts.rules.yml` holds the Prometheus alert rules; every series they use is exported by the backend (`backend/tests/unit/test_alert_rules.py` fails if a rule names one that is not). `ops/monitoring/synthiq-alerts.test.yml` holds `promtool` unit tests for the rules.

What you must provide: a Prometheus that scrapes the backend's `/metrics` with `Authorization: Bearer <METRICS_TOKEN>` (with no `METRICS_TOKEN` set, nobody may read it), in a scrape job named exactly `synthiq-voice-api` (the "metrics down" rule keys on it); that file loaded under `rule_files:`; and an Alertmanager whose routes match on the `severity` label, `page` (wake someone) and `warn` (look in office hours). Neither Prometheus nor Alertmanager is part of this repository's compose files.

Check the rules before loading them (no server needed):

```bash
docker run --rm --entrypoint sh -v "$PWD/ops/monitoring:/rules:ro" prom/prometheus:v2.55.1 \
  -c "promtool check rules /rules/synthiq-alerts.rules.yml && promtool test rules /rules/synthiq-alerts.test.yml"
```

Not alertable today, because the backend exports no metric for them: HTTP 5xx rate, webhook signature failures, tool timeouts, and webhook arrivals (so "no calls arriving" cannot be detected). Add the metric first, then the rule. The header of the rules file repeats this.

## Troubleshooting

### Build Fails

**Check Coolify build logs:**
- Look for npm/pip errors
- Verify Dockerfile paths are correct

**Common fixes:**
```bash
# If node_modules issues
rm -rf frontend/node_modules frontend/.next
git add -A && git commit -m "Clean build" && git push
```

### Backend Won't Start

**Check logs:**
```bash
# In Coolify, click backend service → Logs
```

**Common issues:**
- Database not ready: Check postgres container health
- Missing env vars: Verify all required vars are set
- Migration failed: Check alembic output in logs

### Webhooks Not Working

1. **Verify domain is accessible:**
   ```bash
   curl https://api.synthiqvoice.com/health
   ```

2. **Check Telnyx webhook URL** is exactly:
   ```
   https://api.synthiqvoice.com/webhooks/telnyx/voice
   ```

3. **Check backend logs** for webhook errors

### WebSocket Connection Fails

- Ensure `wss://` URL is correct (not `ws://`)
- Verify Coolify proxy supports WebSocket (it does by default)
- Check SSL certificate is valid

### CORS Errors

- Verify `FRONTEND_URL` env var matches your actual frontend domain
- Include `https://` in the URL

---

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                 COOLIFY SERVER (Azure Germany)               │
│                                                              │
│  ┌──────────────────────────────────────────────────────┐   │
│  │                    Traefik Proxy                      │   │
│  │         (SSL termination, routing)                    │   │
│  └──────────────────────────────────────────────────────┘   │
│           │                           │                      │
│           ▼                           ▼                      │
│  ┌─────────────────┐        ┌─────────────────┐             │
│  │    Frontend     │        │     Backend     │             │
│  │   (Next.js)     │───────▶│   (FastAPI)     │             │
│  │   Port 3000     │        │   Port 8000     │             │
│  └─────────────────┘        └─────────────────┘             │
│                                     │                        │
│                    ┌────────────────┼────────────────┐      │
│                    ▼                ▼                ▼      │
│           ┌─────────────┐  ┌─────────────┐                  │
│           │  PostgreSQL │  │    Redis    │                  │
│           │   Port 5432 │  │  Port 6379  │                  │
│           └─────────────┘  └─────────────┘                  │
└─────────────────────────────────────────────────────────────┘
                              │
                              ▼
                    ┌─────────────────┐
                    │  Telnyx/Twilio  │
                    │   (Webhooks)    │
                    └─────────────────┘
```

---

## Quick Reference

### Call audio and how long it is kept

`synthiq-caller upload` sends the audio of each call after the run itself, one request per file. The audio is kept per workspace for `audio_retention_days` (30 unless the workspace changes it, from 1 to 3650; set it with `PUT /api/v1/workspaces/{id}` and `{"audio_retention_days": 90}`), counted from when the file was stored.

Expired audio is deleted **by the backend itself, with nothing to schedule or switch on**. Every backend process runs an expiry pass when it starts and then every `CALLER_AUDIO_EXPIRY_INTERVAL_MINUTES` (60 by default); on PostgreSQL an advisory lock keeps several workers from all doing it, and deleting an already-deleted file is harmless. A call page or audio request also expires that workspace's due audio first, so a recording past its period is never served in the gap between passes. The row is kept, marked expired, and the call page then says "Recording expired" rather than showing a player.

This is independent of `RETENTION_SWEEP_ENABLED`, which stays off by default and covers the other call data, not audio. `scripts/expire_caller_audio.py` still exists as an extra (a manual or cron pass, `--dry-run` to count; exits 1 if a file could not be deleted).

Deleting a run, replacing a run on upload, and erasing an account delete the audio at once, files first and then rows; a file that will not delete is reported (the run is kept, or the erasure is marked incomplete) rather than left behind unsaid. Account export lists each stored recording with the date it will be deleted after.

The call page plays audio through the API with the signed-in user's token: the browser cannot attach it to an audio element, so the page downloads each recording and plays it from memory. Long recordings are therefore downloaded whole before they play.

### Generate Secure Passwords

```python
# Run this to generate secrets
import secrets
print(f"SECRET_KEY={secrets.token_hex(32)}")
import base64
print(f"CREDENTIAL_ENCRYPTION_KEYS=k1:{base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}")
print(f"POSTGRES_PASSWORD={secrets.token_urlsafe(24)}")
print(f"REDIS_PASSWORD={secrets.token_urlsafe(24)}")
print(f"ADMIN_PASSWORD={secrets.token_urlsafe(16)}")
```

### Webhook URLs

| Webhook | URL |
|---------|-----|
| Telnyx Voice | `https://api.YOUR-DOMAIN/webhooks/telnyx/voice` |
| Telnyx Status | `https://api.YOUR-DOMAIN/webhooks/telnyx/status` |
| Telnyx Answer | `https://api.YOUR-DOMAIN/webhooks/telnyx/answer` |
| Twilio Voice | `https://api.YOUR-DOMAIN/webhooks/twilio/voice` |
| Twilio Status | `https://api.YOUR-DOMAIN/webhooks/twilio/status` |

### Health Check Endpoints

| Service | URL |
|---------|-----|
| Backend | `https://api.YOUR-DOMAIN/health` |
| API Docs | `https://api.YOUR-DOMAIN/docs` |
| Frontend | `https://YOUR-DOMAIN` |

---

## Support

If deployment fails:
1. Check Coolify logs for each service
2. Verify all environment variables are set
3. Ensure domains are properly configured with SSL
4. Test webhook URLs are accessible from internet

---

## Behaviour changes: tenant isolation and start-up checks (November 2026)

Read this before upgrading an existing deployment. Each item changes what a running instance does.

### The deployment will not start until these are set

`docker-compose.prod.yml` no longer has a default for any credential. Compose stops with a message naming the variable if one is missing:

- `POSTGRES_PASSWORD`
- `REDIS_PASSWORD`
- `ADMIN_EMAIL`
- `ADMIN_PASSWORD`

If your deployment was running on the old defaults, the database and Redis already hold those passwords. Change the password inside Postgres (`ALTER USER ... PASSWORD ...`) and set the same value in `POSTGRES_PASSWORD`; changing the variable alone does not change an existing database.

### The backend refuses passwords this repository has shipped

Outside `DEBUG=true` the backend stops at start-up when:

- the database or Redis password is one of the old defaults or example values;
- there are no users yet and `ADMIN_PASSWORD` is a shipped value;
- an administrator account still has a shipped password stored.

For the last case, set `ADMIN_EMAIL` to that account's address and `ADMIN_PASSWORD` to a new value, then start again. The stored password is replaced at start-up.

### Sign-up is closed

`POST /api/v1/auth/register` answers 403 unless `ALLOW_PUBLIC_SIGNUP=true`. The administrator creates accounts:

```bash
curl -X POST https://api.YOUR-DOMAIN/api/v1/auth/users \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"email": "clinic@example.com", "username": "Clinic", "password": "..."}'
```

To switch an account off or back on (it loses access on its next request, not when its token expires):

```bash
curl -X POST https://api.YOUR-DOMAIN/api/v1/auth/users/42/disable -H "Authorization: Bearer $ADMIN_TOKEN"
curl -X POST https://api.YOUR-DOMAIN/api/v1/auth/users/42/enable  -H "Authorization: Bearer $ADMIN_TOKEN"
```

### One owner per phone number

- The migration `d2f5a8c31b47` adds a unique index on live phone numbers. If two live records already hold the same number, the upgrade stops, changes nothing, and prints the record and owner ids that collide. Release or delete the wrong record and run it again.
- A second account that registers a number another account holds gets 409.
- An agent's phone field only accepts a number registered to the same account. A carrier id from the agent page's number list is still accepted.
- An inbound call reaches only an agent in the account that holds the number.

### Requests that now answer 404 or 403

- Another account's agent id on the tool, realtime token, realtime session, transcript and phone-number assignment routes: 404.
- Another account's workspace or agent when creating a campaign: 404.
- A tool the agent's owner did not enable, on `POST /api/v1/tools/execute` and on phone calls: refused.

### Operational endpoints

- `/docs`, `/redoc` and `/openapi.json` answer 404 unless `ENABLE_API_DOCS=true`.
- `/metrics` answers 404 unless `METRICS_TOKEN` is set and the scraper sends it as `Authorization: Bearer <token>`.
- `/health/detailed` and `/health/loop-lag` answer 404 unless the request carries the same `Authorization: Bearer <METRICS_TOKEN>` as `/metrics` (they show the active-call count, the pid and the feature list). `/health`, `/health/ready` and `/health/live` stay public for the Docker and load-balancer probes. `/health/db` and `/health/redis` stay public but answer only `healthy` or `unhealthy`, with no error text.
- Ports 8000 and 3000 are no longer published on the host. The reverse proxy reaches both services over the compose network. Anything that called `http://SERVER-IP:8000` directly must use the public address.
- The backend container runs as user `app` (uid 10001), not root.

### Outbound requests and webhooks

- The QA alert webhook, the Slack alert webhook and the Azure OpenAI endpoint must be `https://` and must resolve to public addresses. A private destination your own operator needs (an Azure private endpoint, for example) goes in `OUTBOUND_ALLOW_PRIVATE_HOSTS` as a JSON list of host names.
- A Shopify shop domain must be `<name>.myshopify.com`.
- A Telnyx webhook whose timestamp is more than five minutes from the server's clock is refused (`TELNYX_WEBHOOK_MAX_AGE_SECONDS`). Keep the server's clock synchronised.

### New settings

| Setting | Default | Meaning |
|---------|---------|---------|
| `ALLOW_PUBLIC_SIGNUP` | follows `DEBUG` | Whether anyone may create an account |
| `COOKIE_DOMAIN` | unset | Parent domain of the dashboard and API hosts (`.example.com`). Required when they are different hosts: the session marker cookie must be visible to the dashboard server, which redirects `/dashboard/*` to login without it. The dashboard and API must be the same site (same registrable domain) |
| `COOKIE_SECURE` | on unless `DEBUG` | Secure flag of the session cookies. Leave on behind HTTPS |
| `ACCESS_TOKEN_EXPIRE_MINUTES` / `REFRESH_TOKEN_EXPIRE_DAYS` | 15 / 7 | Access token and refresh-cookie lifetimes |
| `ENABLE_API_DOCS` | follows `DEBUG` | Serve the interactive API documentation |
| `METRICS_TOKEN` | unset | Bearer token required to read `/metrics`, `/health/detailed` and `/health/loop-lag` |
| `TELNYX_WEBHOOK_MAX_AGE_SECONDS` | `300` | Oldest signed Telnyx webhook accepted |
| `OUTBOUND_ALLOW_PRIVATE_HOSTS` | `[]` | Host names the server may call although they are private |
