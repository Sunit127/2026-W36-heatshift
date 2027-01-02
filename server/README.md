# HeatShift API

Optional FastAPI service for explicit team sharing; the browser client remains useful with no server.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r server/requirements.txt
uvicorn server.app:app --host 127.0.0.1 --port 8000
```

Use a persistent SQLite path, narrow CORS origins, HTTPS termination, and a reverse proxy that excludes plan bodies from logs. `HEATSHIFT_CORS_ORIGINS` accepts a comma-separated list of exact `http://` or `https://` origins (no paths, credentials, `null`, or `*`); invalid entries stop startup instead of silently weakening the browser boundary. An empty value disables cross-origin browser access. SQLite connections use WAL mode, a five-second busy timeout, and foreign-key enforcement so short concurrent reads/writes do not fail unnecessarily. Share tokens are bearer capabilities and expire after 30 days by default; configure `HEATSHIFT_SHARE_TTL_SECONDS` between 5 minutes and 365 days when a different retention window is justified. Expired shares are rejected during reads and purged during service activity and by an idle background cleanup loop. Configure `HEATSHIFT_CLEANUP_INTERVAL_SECONDS` between 60 seconds and 24 hours (one hour by default). Rotate/delete the database if exposed. The API is a planning aid and makes no medical or regulatory determination. It accepts source conditions only and rejects client-supplied `heatIndex` or `tier` conclusions so untrusted derived guidance cannot be stored as team data.

Rate limiting uses the direct socket peer by default. Short-lived quota buckets
are stored in SQLite, shared across API workers, and keyed by an
installation-specific HMAC so plaintext client addresses are not retained. Old
buckets are removed as new requests arrive, and the table fails closed at
10,000 active client buckets. If and only if the API is
behind a reverse proxy, set `HEATSHIFT_TRUSTED_PROXIES` to that proxy's exact IP
addresses or CIDR networks, for example `127.0.0.1/32,::1/128`. The API then
walks `X-Forwarded-For` from the trusted edge and uses the first untrusted
address as the client key. Invalid configuration prevents startup; malformed or
overlong forwarding chains fall back to the socket peer. Never trust a broad
public network, and have the proxy replace—not append untrusted values to—the
incoming forwarding header. The SQLite limiter coordinates processes that
share the same database volume. Keep a trusted-edge limit as the first line of
defense for high-volume or multi-host deployments; SQLite is not a distributed
denial-of-service shield.

Endpoints: `GET /healthz` for process liveness, `GET /readyz` for SQLite integrity/write readiness, `POST /api/v1/plans`, `GET /api/v1/plans/{share_token}`, and `DELETE /api/v1/plans/{share_token}` for explicit share deletion. Point load balancer readiness checks at `/readyz`; it runs SQLite's limited-error quick check and a rolled-back write probe. Request bodies are capped at 64 KiB by received byte count, including streamed/chunked requests.

On startup the service creates an expiry index if missing, including after
restoring an older backup. Allow extra disk space and startup time for the
first build. Cleanup uses an indexed time range. Large expiry batches still
take the SQLite writer lock, and the readiness integrity scan still reads
the database. Send team requests straight to the final API origin because
the client rejects redirects and omits cookies.

### Recovering a lost save response

Upgrade all API workers before publishing the v15 client. Set the final API
origin in `config.js` before building, for example:

```js
globalThis.HEATSHIFT_API_BASE = 'https://api.heatshift.example';
```

The deployment check accepts that single assignment or the shipped
`globalThis.HEATSHIFT_API_BASE || '…'` fallback with line comments.
Add the exact API origin to the static site's `connect-src` for cross-origin
hosting. Forward `Idempotency-Key` on POST and allow it in CORS preflights.
Redact the header and request bodies from logs. Run `npm run deploy:check` from the project root
with the deployment arguments below to check the new preflight policy.

The optional key is 32 random bytes encoded as 64 lowercase hex characters.
Treat it as sensitive. Resending it with the same validated fields returns
201 with the original retrieval credentials and timestamps. A changed payload
returns 409. A malformed key returns 400. A missing key creates a fresh
record for legacy clients. Every attempt counts against the usual quota.

Startup migration 3 adds a nullable digest and unique index to the existing
table. Only the SHA-256 digest is stored alongside the copy. Deletion or
expiry removes the association, so a later POST can create another copy.
The browser keeps the pending key in page memory while the save is unconfirmed.
Backups can restore an earlier copy and its retry association.

### Readiness during recovery

After a migration or restore, check `GET /readyz` before routing traffic.
The probe checks all three migration records and the rate-limit salt, then tries
synthetic inserts into `plans` and `rate_limit_buckets` in one transaction.
It rolls back the transaction so probes consume no quota or saved storage.
A missing table, incompatible column, rejected insert or busy writer can
return a generic HTTP 503. Check `/healthz` separately for process liveness.

The probe uses a 100 ms SQLite busy timeout for acquiring the writer lock.
The integrity scan and disk I/O can take longer. Space out checks, allow
retries for brief contention and restrict probe traffic at the reverse proxy.
If failures persist, inspect the database and migration history before
returning the instance to service.

## Deployment check

After every host, CDN, proxy, API-origin, or security-policy change, run the
deployment audit against the public URLs:

```bash
npm run deploy:check -- \
  --static-url https://heatshift.example \
  --api-url https://api.heatshift.example
```

The audit reads the generated `dist/sw.js` release header as data and checks
the worker source and every offline file against that release. Both the app
root and `index.html` must serve the same HTML and enforce the static security
headers. Serve each asset with its expected MIME type and a cacheable policy.
The worker itself requires the separate revalidation policy in `_headers`. Keep each
file within 1 MiB. When changing the build list, update the audit paths and
fixtures together.

If a path fails integrity, check for a partial rollout or CDN rewriting. Publish
the entire configured build atomically, purge stale responses and rerun the
audit. A consistent release can still be stale or malicious. Compare the worker
with the trusted build artifact and test offline installation in a browser.

It fails unless the live client has the expected CSP, framing, MIME, referrer,
cross-origin, HSTS, and cache controls; `config.js` points at the tested API;
the service worker is not served from a long-lived cache; `/healthz` and
`/readyz` succeed with hardened API headers; and CORS accepts the exact client
origin without reflecting an unrelated origin. `--allow-http` exists only for
loopback smoke environments and cannot waive HTTPS for a remote host. Run this
from outside the production network as well as from the operator environment,
because CDN and edge policies can differ by route or point of presence.

## Backup and restore

Retention cleanup runs in-process every hour by default and also during relevant requests. Monitor database size; multi-process deployments may run the idempotent cleanup in each worker. The administration module uses SQLite's online backup API, validates integrity, schema, migration state, and stored JSON, removes short-lived rate-limit buckets from the copy, writes through an atomic temporary file, refuses to overwrite an existing backup, and restricts new backup files to mode `0600`:

```bash
mkdir -p backups
python3 -m server.db_admin verify
python3 -m server.db_admin backup backups/heatshift-$(date -u +%Y%m%dT%H%M%SZ).sqlite3
```

Enforce backup retention separately from application-data expiry. The prune
command recognizes only the exact timestamped names above, verifies the newest
protected copies before selecting older ones, preserves at least `--keep`
copies, rejects symlinks and suspicious future timestamps, and is a dry run
unless `--apply` is present:

```bash
python3 -m server.db_admin prune backups --retention-days 35 --keep 3
python3 -m server.db_admin prune backups --retention-days 35 --keep 3 --apply
```

Schedule the apply form only after reviewing a dry run and monitoring its exit
status. The command ignores unrelated filenames and does not manage off-host
replicas; apply equivalent retention to encrypted replicas through the storage
provider. Keep at least one independently tested off-host recovery point.

Test restores on a non-production copy first. For an actual restore, stop Uvicorn, confirm that no process has the database open, and ensure a clean SQLite shutdown has removed `-wal`/`-shm` sidecars. The restore command requires an explicit acknowledgement, verifies the incoming backup, and retains a verified timestamped safety copy of the current database:

```bash
python3 -m server.db_admin restore backups/heatshift-20261220T120000Z.sqlite3 \
  --confirm-service-stopped
python3 -m server.db_admin verify
```

Use `--database /absolute/path/to/heatshift.sqlite3` when `HEATSHIFT_DB_PATH` is not set. Backups contain bearer share capabilities and plan data. Store them outside the web root, encrypt them at rest, restrict access, exclude paths and tokens from logs, and delete them according to the same retention policy. Replicate backups off-host and regularly prove that a restored copy reaches `/readyz`; a backup that has never been restored is not a recovery plan.
