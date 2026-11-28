# Staging (S1-R57)

Staging is the backend, Postgres, SeaweedFS, LiveKit and the Voice Agent worker on one machine, run from the same images as dev but configured like a real deployment. There is no CI/CD: someone with access to the machine pulls the repo and runs compose.

Synthetic data only. Do not load MIMIC or hospital data into staging until the checklist in [security.md](security.md) is done.

## What is different from dev

`docker-compose.staging.yml` is layered over `docker-compose.yml`:

- `MEDX_ENVIRONMENT=staging`: the backend refuses the dev JWT secret, the dev S3 secret, fake LiveKit tokens and `*` in CORS, and the demo seed refuses to run;
- the backend reads the staging env file (`MEDX_STAGING_ENV_FILE`), never the repo's dev `.env`;
- JSON log lines on stdout;
- the code baked into the image: no source mounts, no `--reload`;
- no demo users or patient;
- `restart: unless-stopped` on every service;
- Postgres and S3 are not published on host ports; the backend and LiveKit signalling are published on `127.0.0.1` only, and LiveKit media (ICE) on every interface (see "LiveKit and voice");
- LiveKit runs out of dev mode and advertises `LIVEKIT_NODE_IP` for media, not `127.0.0.1`;
- the voice worker always runs (no `voice` profile);
- `/docs`, `/redoc` and `/openapi.json` are off (set `MEDX_DOCS_ENABLED=true` to turn them on);
- the compose project is `medx-staging`, so its volumes are separate from dev's.

## Environment variables

Put them in one env file outside the repo (for example `/etc/medx/staging.env`, readable only by the people who run staging). It is used twice:
- `--env-file` fills in the `${...}` values in the compose files. That is all it does: it does not put variables into the containers.
- `MEDX_STAGING_ENV_FILE`, set inside the same file to the file's own path, is the backend's `env_file`. So the backend gets the staging values (for example `MEDX_GATEWAY_*`) and never the repo's `.env`.

Compose refuses to start if a required one is missing.

| Variable | Required | What it is |
|---|---|---|
| `MEDX_STAGING_ENV_FILE` | yes | This file's own absolute path, e.g. `/etc/medx/staging.env` |
| `POSTGRES_PASSWORD` | yes | Postgres password |
| `MEDX_S3_SECRET_KEY` | yes | S3 secret key (SeaweedFS takes it too) |
| `MEDX_JWT_SECRET` | yes | Signs login tokens; 32+ random characters (`openssl rand -base64 48`) |
| `MEDX_LIVEKIT_URL` | yes | The browser's LiveKit URL, through the TLS proxy, e.g. `wss://livekit.medx-staging.example` |
| `MEDX_LIVEKIT_API_KEY`, `MEDX_LIVEKIT_API_SECRET` | yes | LiveKit key pair (secret 32+ characters); livekit-server, the backend and the worker share it |
| `LIVEKIT_NODE_IP` | yes | The address remote browsers reach for media: the machine's LAN or public IP |
| `MEDX_VOICE_LOCAL_ONLY_ALLOWLIST` | for voice | Comma-separated base URLs we control; see "LiveKit and voice". Empty: every `local_only` session is refused |
| `MEDX_VOICE_SERVICE_TOKEN` | for voice | The worker's `mxs_...` token (see "Users and service accounts") |
| `MEDX_LIVEKIT_INTERNAL_URL` | no | The backend's route to LiveKit's server API; default `http://livekit:7880` |
| `LIVEKIT_MEDIA_BIND` | no | Host address for the media ports 7881/tcp and 7882/udp; default `0.0.0.0` |
| `MEDX_GATEWAY_*` | for model-backed graphs | Configure Providers for text and Reasoning. Set `MEDX_RUNTIME_RULES_ONLY=true` for a rules-only staging run. |
| `MEDX_TMT_DATA_DIR` | no | Host directory with the pharmacy reference data from `uv run scripts/fetch_pharma_data.py` ([TMT reconciliation](tmt-reconciliation.md#get-the-reference-data)); default `./data/pharma`. Compose mounts it read-only. |
| `MEDX_CORS_ORIGINS` | no | JSON list of dashboard origins, e.g. `["https://medx-staging.example"]` |
| `MEDX_FORWARDED_ALLOW_IPS` | no | Address of the reverse proxy as the container sees it, so the real client IP is used (login limit) |
| `MEDX_LOG_LEVEL` | no | `INFO` by default |
| `BACKEND_HOST_PORT`, `LIVEKIT_HOST_PORT` | no | Host ports for the backend (8000) and LiveKit signalling (7880) |

Every other `MEDX_*` setting (timeouts, pool size, login limit) is listed in `.env.example` with its default.

## Bring it up

```bash
ENV=/etc/medx/staging.env
S="docker compose --env-file $ENV -f docker-compose.yml -f docker-compose.staging.yml"
$S up -d --build --wait postgres s3 backend livekit   # first time: everything but the worker
curl -s localhost:8000/health/ready     # {"status": "ok", ...}
# Make the worker's service account (next section), put its token in $ENV as MEDX_VOICE_SERVICE_TOKEN, then:
$S up -d --build --wait
```

The worker stops at start-up (and restarts) until `MEDX_VOICE_SERVICE_TOKEN` is set, so make the token before the first full `up`.

The backend runs `alembic upgrade head` before it starts, so pulling and running `$S up -d --build --wait` again deploys a new version. To stop it: `$S down` (add `-v` only if you really mean to delete the data).

Put a reverse proxy with TLS (Caddy, nginx) in front of port 8000 and of LiveKit's 7880 (WebSocket upgrade on). The backend sends `Strict-Transport-Security` outside dev, so serve it over HTTPS only.

For the staff site, point its public HTTPS hostname at the Next.js process. Bind the Next.js port to a private interface, and set `MEDX_BACKEND_URL` on that process to the backend's internal URL. The proxy must preserve the original `Host` and overwrite `X-Forwarded-Proto` with the client-facing scheme. Disable response buffering for the staff events stream. These settings let the site validate the browser's Origin and issue a Secure, HttpOnly login cookie.

## LiveKit and voice

There are two LiveKit URLs, and they are different:
- `MEDX_LIVEKIT_URL` is what the browser gets (`server_url`): `wss://...` through the TLS proxy to `127.0.0.1:7880`.
- `MEDX_LIVEKIT_INTERNAL_URL` is what the backend calls for the server API (CreateRoom, CreateDispatch, DeleteRoom): `http://livekit:7880` inside compose.
- The worker shares the `livekit` container's network and uses `ws://127.0.0.1:7880`, and reaches the backend at `http://backend:8000`.

`MEDX_VOICE_LOCAL_ONLY_ALLOWLIST` is read by both the backend and the worker. A `local_only` session runs only if all four URLs are on it, for example:

```
MEDX_VOICE_LOCAL_ONLY_ALLOWLIST=wss://livekit.medx-staging.example,http://livekit:7880,ws://127.0.0.1:7880,http://backend:8000
```

Otherwise the backend answers 409 `livekit_not_allowlisted` when a session is created or read, and sends no dispatch. Never list a hosted LiveKit (`*.livekit.cloud`).

Media does not go through the proxy. LiveKit advertises `LIVEKIT_NODE_IP` with TCP 7881 and UDP 7882, so open those two ports to the browsers' network in the firewall. If `LIVEKIT_NODE_IP` were `127.0.0.1`, a browser on another machine would connect for signalling but get no audio.

Room auto-create is off: only the backend's CreateRoom makes a room. After a session ends, the backend deletes the room, and the patient's still-valid join token can't open it again.

### Two-machine media smoke test

Run this after any change to LiveKit, the proxy or the firewall. Machine A runs staging; machine B is a laptop on the same network (or the internet, if `LIVEKIT_NODE_IP` is public). Synthetic patient only.

1. On A: `$S ps` shows `livekit`, `backend` and `voice` running; `$S logs voice | grep -i registered` shows the worker registered.
2. On A: check the media ports are published on the right address: `ss -lntu | grep -E ':788[12]'` shows `0.0.0.0:7881` (tcp) and `0.0.0.0:7882` (udp), or `LIVEKIT_MEDIA_BIND`.
3. On B: `nc -vz <LIVEKIT_NODE_IP> 7881` connects, and `curl -sI https://<MEDX_LIVEKIT_URL host>` answers through the proxy.
4. On B: log in to the dashboard as a nurse, create a synthetic patient, and start a voice session. The answer has `server_url` = `MEDX_LIVEKIT_URL` and a token. A 409 `livekit_not_allowlisted` means the allowlist is missing one of the four URLs.
5. On B: join with the token (the dashboard, or a LiveKit client we host ourselves; don't paste tokens into hosted web apps) and allow the microphone. You should hear the agent's greeting, or see it as a `medx.transcript` data message with `MEDX_VOICE_TTS=text`.
6. Answer a few questions. On A: `$S logs voice` shows the session's id moving to `extracting` and `completed`, with codes only, never transcript text.
7. On B, in the browser's WebRTC internals (`chrome://webrtc-internals`), the selected ICE candidate pair's remote address is `LIVEKIT_NODE_IP`, not `127.0.0.1`.
8. After the session ends, the room is gone: rejoining with the same token fails.

If step 5 connects but there is no audio, check `LIVEKIT_NODE_IP` and the firewall for 7881/tcp and 7882/udp first.

## Users and service accounts

There is no sign-up and no demo user. Create accounts with the admin CLI inside the container:

```bash
C="$S exec backend"
$C python -m medx_backend.admin create-user --username nurse-a --name "Nurse A" --role nurse   # asks for a password
$C python -m medx_backend.admin create-service --name voice-1 --kind voice_agent              # prints the token once
$C python -m medx_backend.admin list
```

Also `set-password`, `deactivate-user` and `deactivate-service`. Give the service token to the Voice Agent through the staging env file (`MEDX_VOICE_SERVICE_TOKEN`), never in chat or git.

## Logs

```bash
docker compose -p medx-staging logs -f backend
docker compose -p medx-staging logs backend | grep '"status": 5'      # server errors
docker compose -p medx-staging logs backend | grep '<request id>'      # one request's story
docker compose -p medx-staging logs -f voice livekit                  # the voice worker and LiveKit
```

Each request writes one access line: method, route template (`/patients/{patient_id}/items`, never the real path), status, duration and the caller's user or service id. Every response has an `X-Request-ID` header; when someone reports a problem, ask for it and search the logs for it. Errors show the exception type and code location but not the exception message. Logs never hold request bodies, query strings, tokens or patient data, so they may be shipped to a log store. The audit log (who did what to which patient) is in Postgres; admins read it at `GET /internal/audit`.

The login limit (5 failures per username and IP in 5 minutes) is counted in memory in each process. A restart clears it, and it isn't shared if you run several backend processes.
