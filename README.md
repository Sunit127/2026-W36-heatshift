# HeatShift

HeatShift is a responsive, installable, offline-first planning aid for workers, supervisors, volunteers, and small teams preparing for work in hot conditions. It converts basic conditions and work factors into a briefing card with a planning tier, check-in rhythm, reassessment schedule, checklist, and printable timeline.

It is **not** a medical device, heat-exposure limit, or substitute for local regulation, a qualified safety professional, or an employer heat program.

## User stories

- As a crew lead, I can turn conditions into a consistent pre-shift discussion.
- As a worker, I can see when buddy checks and plan reviews are expected.
- As a small organization, I can save, reopen, print, and export plans without an account.
- As a user with unreliable connectivity, I can use the app after its first successful load.

## Architecture

HeatShift has a dependency-free offline-first client and an optional FastAPI/SQLite team-sharing service. `logic.js` contains pure heat-index and planning logic; `app.js` owns DOM interactions and device-local persistence; `sw.js` caches the app shell. Plans stay in browser `localStorage` by default, can be exported and re-imported as validated JSON, and are sent to the service only after an explicit share action. There is no analytics, location access, or third-party API.

## Run

Requirements: Node.js 20+. Python 3 is needed only for the optional team API.

```bash
npm install
npm run verify
npm run preview
```

Open `http://localhost:8080`. To test install/offline behavior, use a browser that supports service workers and PWA installation. The manifest includes 192 px and 512 px maskable PNG icons, a stable app identity, and an app-relative scope for consistent installed presentation.

## Build and tests

```bash
npm run check   # JavaScript syntax checks
npm test        # Node unit tests for critical planning logic
npm run build   # Copies deployable files to dist/
npm run preview # Serves dist/ locally with the production security headers
npm run smoke   # Serves dist/ and checks the primary route and logic asset
npm run e2e     # Exercises the frontend capability client against live FastAPI
npm run test:browser # Runs rendered keyboard, WCAG, recovery, and responsive checks
```

The browser suite uses Chromium and axe-core. Install its runtime once with
`npx playwright install chromium`; CI installs the browser and its Linux system
dependencies automatically.

No configuration or credentials are required. `.env.example` documents the optional smoke-test port.

## Continuous verification

The checked-in [GitHub Actions workflow](.github/workflows/verify.yml) runs on every push to `main` and every pull request. It executes the exact frontend commands below, the FastAPI test suite, a live health/create/fetch API smoke test, a high-severity npm audit, and a tracked-file secret scan.

```bash
npm ci
npm run check
npm test
npm run build
npm run smoke
npx playwright install chromium
npm run test:browser
python -m pip install --requirement server/requirements.txt
PYTHONPATH=. python -m pytest server/tests -q
npm audit --audit-level=high
```

The live API check starts Uvicorn on `127.0.0.1:8000`, waits for `/readyz`, creates a validated plan, and fetches it by its returned bearer token. The CI job is a guardrail, not a security guarantee; review CORS, trusted-edge abuse controls, and SQLite access controls before production use.

## Offline verification

Run `npx playwright install chromium` and `npm run test:browser`. The offline
tests install the real worker, seed an unrelated cache, disconnect Chromium,
reload and run the sample. They also check that a query variant cannot replace
the offline configuration. Serve the shell at stable public URLs. Redirects,
private or no-store responses, and failed downloads prevent a new installation.
Set the public API origin in `config.js` before running `npm run build`.
Publish the entire `dist/` directory together. The v18 build embeds a SHA-256
digest for each offline file in `sw.js`. Both the directory URL and
`index.html` must serve the same HTML bytes. Disable CDN transformations
such as script injection and automatic minification. Rebuild after any change,
including a configuration edit. Serving the source tree directly skips these
build checks.

The browser checks each download against the worker's release during
installation. A missing file, an HTML fallback for a module or a file from
another build prevents activation. A working installation keeps its offline
files until a complete release takes over. Online requests still use the
network, so a partial deployment can disrupt online use. After deployment,
reload online, wait for the new worker to activate, disconnect and run the sample.
For a 502, 503 or 504 on a listed static URL without a query, the worker uses
its cached copy when available. Local work can continue with older guidance
during an outage. Team requests still require a functioning API.
Use a dedicated origin for each app because scripts on one origin share storage.

## Static deployment security

`npm run build` copies `_headers` into `dist/`. Static platforms that support
the Netlify-style headers file can consume it directly; on other hosts,
translate the same values into the host or reverse-proxy configuration. The
policy denies framing, plugins, inline scripts/styles, ambient browser
permissions, and off-origin connections. It also keeps unhashed application
files revalidated so safety guidance and service-worker updates do not remain
stale. CI parses the policy, checks the document for incompatible inline code,
and runs the rendered browser suite with the built headers applied.

The checked-in `connect-src 'self'` policy supports local-only use and an API
reverse-proxied under the same origin. Set the API origin in `config.js`; its
empty default keeps sharing disabled. If the optional API is hosted on a
different origin, add only its exact HTTPS origin to `connect-src` and set the
API CORS origin to the exact static-site origin. Do not add wildcards,
`'unsafe-inline'`, or `'unsafe-eval'`. Deploy over HTTPS before relying on HSTS,
and confirm the live response after every host change:

```bash
curl -sSI https://heatshift.example/ | grep -Ei \
  'content-security-policy|strict-transport-security|x-content-type-options'
```

## Local history recovery

This browser holds up to 25 plans. When the list is full, export your history and remove entries before saving more. Both manual saves and imports preserve existing records at capacity. Import a JSON export of up to 1 MiB. All entries must validate and fit together. A failed import leaves the stored list intact. Importing a duplicate creates a separate copy.

If the list has changed since you opened it, deleting one entry or clearing the list refreshes the cards and asks you to review them first. To discard unreadable history, preserve a backup, reload and confirm clearing the list. You can then import a valid backup.

Tabs running this version take turns saving, importing and deleting on browsers with Web Locks. A queued change reads the latest list when its turn starts. If the browser rejects the lock, retry the action. Browsers without Web Locks and tabs running older versions can still overwrite simultaneous changes. Use one tab in those cases.

## Validation, errors, and accessibility

Inputs have explicit bounds and helpful errors. Results are announced through a live region, forms and controls have labels, keyboard focus is visible, colors are not the sole tier indicator, and layouts adapt down to small screens. Unreadable history blocks new writes, and JSON imports are rejected before reading when they exceed 1 MiB.

## Privacy and security

- All plan data stays in this browser unless the user explicitly exports or shares it.
- Local mode requires no account, cookies, remote database, analytics, or location access.
- Exported JSON may reveal shift names and times; users should store it appropriately.
- Text is rendered with DOM `textContent`; user input is not injected as HTML.
- The service worker only caches same-app static files.

## Evidence and rationale

WHO says heat stress is a leading cause of weather-related deaths and that heat risks are increasing. ILO research published 13 August 2026 highlights occupational risks and prevention measures including water, rest, adapted schedules, training, and acclimatization.

- [WHO — Heat and health](https://www.who.int/news-room/fact-sheets/detail/climate-change-heat-and-health)
- [ILO — Climate-Related Heat Stress and Occupational Mortality in Colombia](https://www.ilo.org/publications/climate-related-heat-stress-and-occupational-mortality-colombia)

An offline PWA fits because workers may have weak connectivity, shared devices, low budgets, and no appetite for another account.

## Limitations

- The estimated heat index uses air temperature and humidity; it does not measure radiant heat, wind, or metabolic rate like WBGT assessment can.
- Planning tiers are deliberately conservative prompts, not exposure thresholds.
- The app does not fetch weather; conditions must be measured or entered by the user.
- Device-local data does not sync between browsers or users.

## Responsible production path

Validate the planning model with occupational-hygiene experts in each intended jurisdiction; localize emergency language and units; add a user-controlled WBGT input without pretending to measure it; conduct field usability and accessibility testing; define a reviewed content-update process; and deploy the static build behind HTTPS with a strict Content Security Policy.

## Optional team-sharing backend

Use an exact HTTPS API origin. HTTP is accepted only for localhost, 127.0.0.1
or [::1] during development. Invalid configuration disables team actions.
This tab remembers one link per API origin. If the API changes, switch back
to the original configuration in the same tab and reload to manage its copy.
Expired links disappear locally. The server enforces its own expiry.

Before upgrading to the v16 shell, delete any active team copies you want
removed early or keep their retrieval URLs privately. Older tab entries lack
the issuing origin and are discarded on upgrade. Clearing a tab entry leaves
the server copy subject to its original retention period.

Configure the final API origin directly. Team requests omit cookies, bypass the
HTTP cache and stop at redirects. A ten-second deadline covers the request
and JSON download. If the save is unconfirmed, press the same team button
again on the displayed plan before reloading. The upgraded API returns the original
link and expiry if the copy still exists. The app never retries automatically.
Reloading, generating another result, deleting the copy or letting it expire
starts a new save on the next submission. An inaccessible copy can persist
until retention cleanup.

The default client remains offline-first. When a team explicitly opts in, the FastAPI service in `server/` stores a validated plan snapshot in SQLite and returns an opaque share token. It never changes the planning tier or presents medical/regulatory advice.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r server/requirements.txt
cp .env.example .env
uvicorn server.app:app --host 127.0.0.1 --port 8000
python3 -m pytest server/tests -q
```

Set `HEATSHIFT_API_BASE` in `config.js` to enable the optional “Share with team” action. Without it, the app stays local. After sharing, the client validates that the returned capability is well formed and unexpired, exposes a copyable retrieval URL and delete control, and keeps the active token in tab-scoped `sessionStorage` so those controls survive a reload. A successful delete or closing the tab clears the local capability. `npm run e2e` starts a temporary API and verifies the same frontend module can create, retrieve, delete, and reconcile an already-absent share. The API exposes `GET /healthz` for liveness, `GET /readyz` for SQLite integrity/write readiness, `POST /api/v1/plans`, `GET /api/v1/plans/{share_token}`, and `DELETE /api/v1/plans/{share_token}`; requests are byte-limited (including streamed bodies), validated, rate-limited, CORS-scoped, and returned with security headers. Share tokens are bearer capabilities, so deploy behind HTTPS and treat them as sensitive.

The [server operations guide](server/README.md#backup-and-restore) documents verified online backups and guarded restores. Backups contain plan data and bearer capabilities; keep them outside the web root on encrypted, access-controlled storage and regularly test recovery on a non-production copy.

Before routing production traffic, run the
[deployment check](server/README.md#deployment-check) against the public static
and API URLs. It verifies the live CDN/header/CSP/cache/CORS/readiness contract;
passing local tests alone cannot prove that a hosting platform preserved it.
