# Security and PDPA (S2-R48)

What the MedX backend does to protect patient data, what it doesn't do yet, and what must be done before any real hospital data reaches it. Thailand's PDPA treats health data as sensitive personal data, so the bar is high. AGENTS.md hard rule 1 still applies: MIMIC and hospital data never leave machines we control.

## What the backend does

**Data policy**
- Every data item and output carries `data_policy`. MIMIC and hospital data are always `local_only` (the contract enforces this), and the policy follows the data into outputs and confirmations (DESIGN.md C5, C6). The Model Gateway refuses to send `local_only` data to an external Provider.
- Patients created over the API are marked synthetic. The demo seed is synthetic only, and it refuses to run outside dev.

**De-identification happens upstream.** The backend stores what it is given. Removing names, dates and IDs from MIMIC or hospital data is the job of the data pipelines and the training side, before anything is loaded. The backend does not check or de-identify.

**Audit**
- Every change (items, files, patients, checkpoint decisions, voice sessions, logins and failed logins) writes an audit entry in the same transaction.
- The audit log, data items, outputs, decisions and events are append-only; Postgres triggers refuse updates and deletes (DESIGN.md C12).
- Admins read it at `GET /internal/audit` (filters: patient, actor, action, time; pages of up to 500).

**Logs**
- One access line per request with the route template, never the real path or query string. No bodies, headers, tokens or passwords.
- Errors keep the exception type and code location, not the message, because messages can hold request values. SQL parameters are hidden from database errors.
- Every response has an `X-Request-ID`, so a problem can be traced without logging data.

**Access**
- Every endpoint except health and login needs a token. Role and scope rules are in one file (`permissions.py`). Services use their own tokens; staff tokens and service tokens can't stand in for each other.
- Passwords are hashed with scrypt; service tokens are stored as sha256. Tokens are never put in URLs.
- Five failed logins for one username from one IP within 5 minutes get 429 for the rest of the window (`MEDX_LOGIN_MAX_FAILURES`, `MEDX_LOGIN_FAILURE_WINDOW_SECONDS`). The count is in memory per process: a restart clears it, and several processes count separately.

**HTTP**
- Every response gets `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, a `Content-Security-Policy` that loads nothing and can't be framed, and `Cache-Control: no-store` (file downloads use a short private cache). Outside dev, also `Strict-Transport-Security`.
- CORS lists exact origins; `*` is refused outside dev and never sent with credentials.
- `/docs` and `/openapi.json` are off outside dev unless `MEDX_DOCS_ENABLED=true`.
- Error responses don't echo what was sent: validation errors name the field and the rule, not the value, and a 500 says only "internal server error".

**Secrets**
- Only in environment variables or an env file outside git. `.gitignore` blocks `.env` and `*.pem`.
- Outside dev the backend refuses to start with the dev JWT secret, the dev S3 secret or fake LiveKit tokens.

**Timeouts.** Database statements stop after 15 s (`MEDX_DB_STATEMENT_TIMEOUT_MS`), and S3 calls have connect and read timeouts, so a stuck query can't hold connections forever.

## Not done yet

- **Reads aren't audited.** Who viewed which patient isn't recorded, only changes. PDPA access reviews will want this.
- **No encryption at rest** beyond what the disk provides. Postgres and SeaweedFS store plain data.
- **No TLS inside compose.** TLS ends at the reverse proxy; traffic between containers is plain.
- **Login is a password only**: no MFA, no lockout that survives a restart, no password expiry.
- **Login tokens last 12 hours and can't be revoked one by one.** Deactivating the user stops them at once.
- **No data retention or deletion process.** Records are append-only by design; how a patient's request to delete or correct data is handled needs a decision.
- **No consent records** in the backend.
- **No backups** set up for staging.
- **No dependency or image scanning** in CI.
- **Readers of the audit log aren't audited.**

## Before any real hospital data

All of these must be true. Tick them in the task tracker, with who checked and when.

- [ ] A data agreement with the hospital says what may be stored, where, for how long, and who may see it.
- [ ] The data is de-identified upstream, and someone other than the person who wrote the pipeline checked a sample.
- [ ] The server is one the project controls, with full-disk encryption, and only named people have shell access.
- [ ] TLS on every connection that leaves the machine; the dashboard is served over HTTPS only.
- [ ] Every secret is new for that server, not reused from dev or staging, and none is in git or chat.
- [ ] Every staff account is personal (no shared or demo accounts), and leavers are deactivated.
- [ ] Reads of patient data are audited, and someone reviews the audit log on a schedule.
- [ ] Backups exist, are encrypted, and a restore has been tested.
- [ ] Logs were checked on that server for patient data (search a day of logs for known patient IDs and names).
- [ ] No external Provider is configured for `local_only` data (the Gateway call log shows none).
- [ ] A retention period and a deletion or correction process are agreed and written down.
- [ ] What happens on a data breach is written down: who to tell and how fast (PDPA: the regulator within 72 hours).
