# Staging (S1-R57)

Staging is the backend, Postgres and SeaweedFS on one machine, run from the same images as dev but configured like a real deployment. There is no CI/CD: someone with access to the machine pulls the repo and runs compose.

Synthetic data only. Do not load MIMIC or hospital data into staging until the checklist in [security.md](security.md) is done.

## What is different from dev

`docker-compose.staging.yml` is layered over `docker-compose.yml`:

- `MEDX_ENVIRONMENT=staging`: the backend refuses the dev JWT secret, the dev S3 secret, fake LiveKit tokens and `*` in CORS, and the demo seed refuses to run;
- JSON log lines on stdout;
- the code baked into the image: no source mounts, no `--reload`;
- no demo users or patient;
- `restart: unless-stopped` on every service;
- Postgres and S3 are not published on host ports; only the backend is, on `127.0.0.1:${BACKEND_HOST_PORT:-8000}`;
- `/docs`, `/redoc` and `/openapi.json` are off (set `MEDX_DOCS_ENABLED=true` to turn them on);
- the compose project is `medx-staging`, so its volumes are separate from dev's.

## Environment variables

Put them in an env file outside the repo (for example `/etc/medx/staging.env`, readable only by the people who run staging) and pass it with `--env-file`. Compose refuses to start if a required one is missing.

| Variable | Required | What it is |
|---|---|---|
| `POSTGRES_PASSWORD` | yes | Postgres password |
| `MEDX_S3_SECRET_KEY` | yes | S3 secret key (SeaweedFS takes it too) |
| `MEDX_JWT_SECRET` | yes | Signs login tokens; 32+ random characters (`openssl rand -base64 48`) |
| `MEDX_LIVEKIT_URL`, `MEDX_LIVEKIT_API_KEY`, `MEDX_LIVEKIT_API_SECRET` | yes | LiveKit for voice sessions |
| `MEDX_CORS_ORIGINS` | no | JSON list of dashboard origins, e.g. `["https://medx-staging.example"]` |
| `MEDX_FORWARDED_ALLOW_IPS` | no | Address of the reverse proxy as the container sees it, so the real client IP is used (login limit) |
| `MEDX_LOG_LEVEL` | no | `INFO` by default |
| `BACKEND_HOST_PORT` | no | Host port; change it if dev runs on the same machine |

Every other `MEDX_*` setting (timeouts, pool size, login limit) is listed in `.env.example` with its default.

## Bring it up

```bash
ENV=/etc/medx/staging.env
docker compose --env-file $ENV -f docker-compose.yml -f docker-compose.staging.yml up -d --build --wait
curl -s localhost:8000/health/ready     # {"status": "ok", ...}
```

The backend runs `alembic upgrade head` before it starts, so pulling and running the same command again deploys a new version. To stop it: the same command with `down` (add `-v` only if you really mean to delete the data).

Put a reverse proxy with TLS (Caddy, nginx) in front of port 8000. The backend sends `Strict-Transport-Security` outside dev, so serve it over HTTPS only.

## Users and service accounts

There is no sign-up and no demo user. Create accounts with the admin CLI inside the container:

```bash
C="docker compose --env-file $ENV -f docker-compose.yml -f docker-compose.staging.yml exec backend"
$C python -m medx_backend.admin create-user --username nurse-a --name "Nurse A" --role nurse   # asks for a password
$C python -m medx_backend.admin create-service --name voice-1 --kind voice_agent              # prints the token once
$C python -m medx_backend.admin list
```

Also `set-password`, `deactivate-user` and `deactivate-service`. Give the service token to the Voice Agent through its own env file, never in chat or git.

## Logs

```bash
docker compose -p medx-staging logs -f backend
docker compose -p medx-staging logs backend | grep '"status": 5'      # server errors
docker compose -p medx-staging logs backend | grep '<request id>'      # one request's story
```

Each request writes one access line: method, route template (`/patients/{patient_id}/items`, never the real path), status, duration and the caller's user or service id. Every response has an `X-Request-ID` header; when someone reports a problem, ask for it and search the logs for it. Errors show the exception type and code location but not the exception message. Logs never hold request bodies, query strings, tokens or patient data, so they may be shipped to a log store. The audit log (who did what to which patient) is in Postgres; admins read it at `GET /internal/audit`.

The login limit (5 failures per username and IP in 5 minutes) is counted in memory in each process. A restart clears it, and it isn't shared if you run several backend processes.
