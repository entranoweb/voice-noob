# Rehearsing a call without a carrier

Reproduces the inbound path on one machine, far enough to see the real answer
document and the real database row. Everything up to OpenAI is covered; the
Realtime leg needs a genuine key and the audio needs a genuine number.

Read this when you have changed the call path and want evidence rather than an
argument. It takes about five minutes.

## 1. Postgres and Redis

Docker is the normal route (`docker compose up postgres redis`). Where there is
no daemon, native binaries work — Postgres refuses to run as root, so it needs
an unprivileged owner and a socket directory it can write:

```bash
useradd -m pgrunner 2>/dev/null
mkdir -p /home/pgrunner/pgdata /var/run/postgresql
chown -R pgrunner /home/pgrunner /var/run/postgresql
su pgrunner -c "/usr/lib/postgresql/*/bin/initdb -D /home/pgrunner/pgdata -U postgres --auth=trust"
su pgrunner -c "/usr/lib/postgresql/*/bin/pg_ctl -D /home/pgrunner/pgdata -l /home/pgrunner/pg.log -o '-p 5432 -h 127.0.0.1' start"
psql -h 127.0.0.1 -U postgres -c "CREATE DATABASE voicenoob;"
redis-server --daemonize yes --port 6379
```

The missing socket directory is the failure that looks like Postgres is broken:
`could not create lock file "/var/run/postgresql/.s.PGSQL.5432.lock"`.

## 2. Environment

Export these rather than writing a `.env` — sourcing a file strips the quotes
from `CORS_ORIGINS` and pydantic then rejects it, which reads like a config bug
in the app and is not one.

```bash
export DATABASE_URL='postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/voicenoob'
export REDIS_URL='redis://127.0.0.1:6379/0'
export SECRET_KEY='0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'
export ADMIN_EMAIL='admin@synthiqvoice.com' ADMIN_PASSWORD='RehearsalPassw0rd!' ADMIN_NAME='Admin'
export CORS_ORIGINS='["https://app.synthiqvoice.com"]'
export DEBUG=false
# The value under test: the answer document is built from this, and setting it
# to something the request could not have produced is what proves it is used.
export PUBLIC_URL='https://api.synthiqvoice.com'
# Required: with DEBUG=false the app refuses to start without it (it encrypts
# stored provider credentials, including the workspace's OpenAI key). Any entry
# of the form "id:<urlsafe-base64 of 32 bytes>" works:
#   python3 -c 'import os,base64;print("k1:"+base64.urlsafe_b64encode(os.urandom(32)).decode())'
export CREDENTIAL_ENCRYPTION_KEYS='k1:2QsSF8A8mY9uffCHhEMfjhL2J0Y37X9EjdYpkQh2dhk='
```

Then the signing key the instance will verify against:

```bash
cd backend
uv run python ../.claude/skills/synthiq-voice-calls/scripts/signed_webhook.py --keygen
export TELNYX_PUBLIC_KEY=$(cat telnyx_rehearsal_key.pub)
```

## 3. Migrate and run

```bash
uv run alembic upgrade head      # must end at a single head: check with `uv run alembic heads`
uv run gunicorn app.main:app -c gunicorn.conf.py --bind 127.0.0.1:8000
```

Use gunicorn, not `uvicorn --reload`: it is what the container runs, and
`gunicorn.conf.py` is part of what you are testing.

Do not stop it with `pkill -f "gunicorn app.main:app"` — the pattern matches
your own shell's command line and kills the terminal running it.

## 4. An agent on a number, through the API

Do this through the API rather than SQL. Writing `agents.phone_number_id`
directly exercises a route the product cannot produce and hides the routing
bug it was written to catch.

```bash
TOK=$(curl -s -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H 'content-type: application/x-www-form-urlencoded' \
  --data-urlencode 'username=admin@synthiqvoice.com' \
  --data-urlencode 'password=RehearsalPassw0rd!' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

AG=$(curl -s -X POST http://127.0.0.1:8000/api/v1/agents -H "authorization: Bearer $TOK" \
  -H 'content-type: application/json' \
  -d '{"name":"Rehearsal","system_prompt":"You book appointments.","voice":"marin","language":"en-US","pricing_tier":"premium"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

# Put the agent in a workspace. Production agents are always in one, and the
# per-workspace lookups (the Telnyx signing key, the Twilio auth token, the
# OpenAI key) are keyed on it. An agent with no workspace skips all three and
# only tests the global fallbacks.
WS=$(curl -s -X POST http://127.0.0.1:8000/api/v1/workspaces -H "authorization: Bearer $TOK" \
  -H 'content-type: application/json' -d '{"name":"Rehearsal workspace"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s -X POST "http://127.0.0.1:8000/api/v1/workspaces/$WS/agents" -H "authorization: Bearer $TOK" \
  -H 'content-type: application/json' -d "{\"agent_id\":\"$AG\"}"

PN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/phone-numbers -H "authorization: Bearer $TOK" \
  -H 'content-type: application/json' \
  -d '{"phone_number":"+15551234567","provider":"telnyx","provider_id":"rehearsal-1"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

curl -s -X PUT "http://127.0.0.1:8000/api/v1/phone-numbers/$PN" -H "authorization: Bearer $TOK" \
  -H 'content-type: application/json' -d "{\"assigned_agent_id\":\"$AG\"}" > /dev/null
```

The admin user is created on first boot from `ADMIN_*`. Login is form-encoded
with `username`, not JSON with `email`. `system_prompt` must be at least 10
characters: a shorter one is a 422 and `AG` comes out empty, which then fails
later with a confusing error.

The workspace link is what the rehearsal does not prove on its own. A Twilio
webhook for a workspace-less agent is refused ("verification is not
configured") unless the global `TWILIO_AUTH_TOKEN` is set, and with one the
workspace's own token is never read. With the agent in a workspace, set the
credentials through the settings API for that workspace rather than the
environment if you want the per-workspace path exercised.

## 5. Place the call

```bash
uv run python ../.claude/skills/synthiq-voice-calls/scripts/signed_webhook.py \
  --url http://127.0.0.1:8000 --to +15551234567
```

A working path returns `<Connect><Stream url="wss://api.synthiqvoice.com/...">`
with `bidirectionalMode="rtp"`. Read the **host**: it came from `PUBLIC_URL`,
and no request to `127.0.0.1` could have produced it, which is the proof.

Then the row:

```bash
psql -h 127.0.0.1 -U postgres -d voicenoob \
  -c "select provider_call_id, direction, status, from_number, to_number from call_records;"
```

### A replay is answered, not refused

The same signed request sent twice does not fail. Inside two minutes the second
one gets **HTTP 200 and the very same document**, token included (a genuine
carrier retry whose first answer was lost must still connect, and the token is
single-use at the socket anyway). After two minutes the same request gets
**HTTP 200 and an empty `<Response></Response>`** with no token. Do not assert a
4xx; that is not what this does. `signed_webhook.py` signs a fresh timestamp on
every run, so it cannot replay. Sign once and post twice:

```bash
uv run python /path/to/replay.py 130   # 130 = seconds to wait before the late post
```

with this as `replay.py` (run from `backend/`, where the key was generated; set
`URL` to your `--bind` address):

```python
import base64, sys, time
from pathlib import Path
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

URL = "http://127.0.0.1:8000"
key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(Path("telnyx_rehearsal_key").read_text()))

def post(path, body, ts=None, wait=0):
    ts = ts or str(int(time.time()))
    sig = base64.b64encode(key.sign(f"{ts}|".encode() + body)).decode()
    time.sleep(wait)
    return httpx.post(URL + path, content=body, headers={
        "content-type": "application/x-www-form-urlencoded",
        "telnyx-signature-ed25519": sig, "telnyx-timestamp": ts,
        "host": "api.synthiqvoice.com", "x-forwarded-proto": "https"})

voice = b"CallSid=v3%3Arehearsal-replay&AccountSid=acct&From=%2B15559876543&To=%2B15551234567&CallStatus=ringing&Direction=inbound"
ts = str(int(time.time()))
first, again = post("/webhooks/telnyx/voice", voice, ts), post("/webhooks/telnyx/voice", voice, ts)
print("first :", first.status_code, "has token:", "token=" in first.text)
print("replay:", again.status_code, "identical to first:", again.text == first.text)
late = post("/webhooks/telnyx/voice", voice, ts, wait=int(sys.argv[1]) if len(sys.argv) > 1 else 0)
print("late  :", late.status_code, repr(late.text.strip()))
```

A wrong signature, a missing one, or a timestamp an hour either side is what is
refused (403).

## 6. The media stream

```bash
uv run python - <<'EOF'
import asyncio, websockets
from websockets.exceptions import ConnectionClosed
async def probe(path):
    try:
        async with websockets.connect(f"ws://127.0.0.1:8000/ws/telephony/telnyx/{path}") as ws:
            print(await asyncio.wait_for(ws.recv(), timeout=8))
    except ConnectionClosed as c:
        print("closed", c.rcvd.code if c.rcvd else "?", c.rcvd.reason if c.rcvd else "")
asyncio.run(probe("00000000-0000-0000-0000-000000000000?direction=inbound"))
EOF
```

This one is refused at the handshake with **HTTP 403**, and that is now the
expected result: the socket admits nobody without the stream token the
answering webhook mints, and this probe carries none. It proves the door is
shut.

To see the bridge answer, present a token. The process that mints it must
share the instance's `SECRET_KEY`, which the exports above arrange:

```bash
uv run python - <<'EOF'
import asyncio, uuid, websockets
from websockets.exceptions import ConnectionClosed
from app.core.stream_token import mint_stream_token
async def probe():
    agent = str(uuid.uuid4())
    token = mint_stream_token(provider="telnyx", agent_id=agent, call_id="")
    url = f"ws://127.0.0.1:8000/ws/telephony/telnyx/{agent}?direction=inbound&token={token}"
    try:
        async with websockets.connect(url) as ws:
            print(await asyncio.wait_for(ws.recv(), timeout=8))
    except ConnectionClosed as c:
        print("closed", c.rcvd.code if c.rcvd else "?", c.rcvd.reason if c.rcvd else "")
asyncio.run(probe())
EOF
```

`4004 Agent not found` is success: the bridge verified the token, accepted the
upgrade, resolved the route and queried the database. That is the same signal
the preflight uses, and the preflight mints its token the same way.

For a real agent, do not build the URL by hand: take the `<Stream url=...>`
from the answer document in step 5. Its token is bound to that call's
identifier and expires two minutes after the webhook answered.

A real agent id closes without a code and logs `workspace_missing_settings` —
correct, and the boundary of this rehearsal. Past that point you need a real
OpenAI key in the workspace, and then a real number to hear anything.

### The row stays `ringing` until a status callback arrives

After the stream ends the call row is still `status=ringing`, `duration_seconds=0`,
with `answered_at` and `ended_at` null. Nothing on the media stream writes the
final state; it is written by the carrier's status callback to
`/webhooks/telnyx/status`. So a rehearsal that stops at the stream, or a live
call on a Telnyx application with no status callback URL set, shows a call that
never completed. Whether Telnyx posts that callback for an inbound TeXML
application has not been observed here; check the application's status callback
URL points at `<PUBLIC_URL>/webhooks/telnyx/status` before calling a deployment
ready.

To see the transition in a rehearsal, post signed status events for the call
(reuse `post()` from `replay.py`; the call id is the `CallSid` from step 5):

```python
post("/webhooks/telnyx/status", b"CallSid=v3%3Arehearsal-pt13&CallStatus=in-progress")
post("/webhooks/telnyx/status", b"CallSid=v3%3Arehearsal-pt13&CallStatus=completed&CallDuration=4")
```

then re-run the `select` from step 5: `completed`, 4 seconds, `ended_at` set.

## 7. Run the suite against Postgres while you are here

```bash
createdb -h 127.0.0.1 -U postgres voicenoob_test
TEST_DATABASE_URL='postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/voicenoob_test' uv run pytest -q --no-cov
```

Green. The 16 failures the sqlite fallback produces are artifacts of sqlite, and
knowing that is worth the two minutes.

## What a rehearsal does not record

Twilio calls store **no turns**: `call_records.turns` stays null and the audio
metrics read `not_measurable`, because the Twilio bridge has no turn recorder.
That is the current state of the code, not a failed rehearsal. Telnyx calls store
turns. The transcript and `termination_reason` are written for both.
