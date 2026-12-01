# Security

Webhook Relay, in this repository, is a demonstration of a version of a service I built: an authenticated API that
accepts events and delivers them as signed webhooks with retries, plus a public, login-free delivery lab (the
"sandbox") where anyone can trigger a synthetic delivery and watch it succeed, retry or fail. The public
demonstration instance runs on a single laptop, exposed through a Cloudflare Tunnel, and may be offline. This
document describes the threat model, what is deliberately open, the safeguards in place, the issues a pre-launch
self-review found and how each was fixed, and the risks that are accepted.

## Threat model

**Assets worth protecting**

- The host machine: memory, CPU and disk must not be exhausted by a visitor.
- Availability of the sandbox for other visitors, and of the operator API for its owner.
- The operator API key, the webhook signing secret and the database credentials.
- Internal services: PostgreSQL, the example receiver and the metrics listeners.
- The delivery history of operator events (durable, never touched by sandbox retention).

**Who is assumed to attack:** anonymous internet users who can reach the public URL and send arbitrary HTTP. They
have no access to the host or the Docker network.

**Out of scope:** a compromised host or Cloudflare account, attacks on Cloudflare itself, and volumetric
denial-of-service that must be absorbed at the edge. The limits below are application-level workload limits.

## Intentionally open

- **The sandbox needs no login.** `POST /demo/runs` accepts only a scenario name (`success`, `temporary_failure` or
  `permanent_failure`). Visitors cannot supply a URL, header, payload or any other value that reaches the
  delivery, so the sandbox cannot be turned into a request forwarder. Abuse is bounded by the quotas below.
- **Run links are capability links.** `GET /demo/runs/{run_id}` needs the run's random bearer token (32 random
  bytes, shown once, valid one hour, stored only as a SHA-256 digest). There is no endpoint that lists runs.
- **API documentation is public.** `/docs` and `/openapi.json` describe the routes; they contain no secrets.
- **Do not send real or personal data.** Sandbox runs carry a fixed synthetic payload. Terminal sandbox runs are
  deleted 24 hours after their token expired. Operator events are kept indefinitely.

## Safeguards

| Area | Safeguard |
| --- | --- |
| Operator authentication | `/v1/*` requires `X-API-Key`, compared in constant time against `OPERATOR_API_KEY` (at least 32 characters; placeholder values starting with `replace-` are refused at startup). After 10 wrong or missing keys from one client within a minute, that client gets `429 too_many_failures` with `Retry-After`, even for a correct key, until the window passes. |
| Destination (SSRF) | The delivery URL comes only from `DESTINATION_URL`, validated at startup: `https`, a host, no credentials or fragment; the only plain-HTTP exception is the bundled Compose receiver in demo mode. No request field reaches the URL or the outgoing headers; the worker does not follow redirects or read proxy variables, and never reads the response body. |
| Outgoing signatures | Every delivery carries `X-Webhook-Timestamp` and `X-Webhook-Signature: v1=<HMAC-SHA256 of timestamp.body>` keyed with `SIGNING_SECRET` (at least 32 characters). Each attempt has an overall deadline of `REQUEST_DEADLINE` seconds (default 10, at most 10). |
| Example receiver | Verifies the signature in constant time, requires exactly one timestamp and one signature header, accepts only ASCII-digit timestamps within 5 minutes (past or future), only the `v1=` scheme, and a body of at most 32 KiB. Malformed input is `401` or `422`, never `500`. It is not published and serves no API documentation. |
| Request size | Bodies over 16 KiB get `413`; the limit is enforced while streaming, including chunked bodies and wrong `Content-Length` headers. Conflicting, negative or non-numeric `Content-Length` is rejected. |
| Slow clients | A body that is not complete within `BODY_READ_TIMEOUT` seconds (default 10, at most 60) gets `408`. One client may have at most 8 requests in flight (`429 too_many_requests`), so it cannot hold the server's concurrency slots (Uvicorn `--limit-concurrency 64`, keep-alive 5 s) with stalled bodies. |
| Sandbox quotas | Enforced in PostgreSQL under an advisory lock, so parallel bursts cannot overshoot: 5 creations per client and 30 globally per rolling minute, 1,000 per UTC day, at most 100 unfinished sandbox deliveries, and no new runs once the database reaches `DEMO_STORAGE_LIMIT_BYTES` (default 268435456). Rejections are `429` with `Retry-After`. Status polling is limited to 60 per client and 600 globally per minute. |
| Client identity | The TCP peer by default. `CF-Connecting-IP` is used only with `TRUST_CF_CONNECTING_IP=true` (default `false`) and only when exactly one value is present; `X-Forwarded-For`, `X-Real-IP` and `Forwarded` are never used. IPv4-mapped IPv6 addresses are unmapped, IPv6 clients are keyed by /64, and identities are stored and logged only as HMAC digests. |
| Input validation | Event bodies are strict JSON objects (`extra="forbid"`): finite numbers only, valid UTF-8, bounded nesting, `event_type` without NUL characters, printable-ASCII idempotency keys of at most 128 characters. Invalid input is `422` (or `400`), never `5xx`. |
| Privacy between visitors | Operator endpoints return `404` for sandbox events; sandbox run reads need the per-run token and answer every failure with the same `401`. Run IDs are random UUIDv4. |
| Browser hardening | `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, COOP and CORP on every response, including errors; `Cache-Control: no-store` on `/v1`, `/demo` and `/health`. The demo page loads only same-origin scripts and styles and builds the DOM with `textContent`. The page sets no cookies. |
| Error hygiene | One JSON error shape with a request ID; no stack traces, SQL, paths or versions. A database failure is `503 service_unavailable`. The `Server` header is suppressed. Logs are JSON, never contain keys, tokens or bodies, and identify clients only by a truncated HMAC. |
| Internal services | PostgreSQL, the receiver and both Prometheus listeners (`METRICS_PORT` default 9090, `WORKER_METRICS_PORT` default 9091; `0` disables) are not published. `/metrics` on the public port answers `404`. Only `127.0.0.1:8000` is published on the host. |
| Containers | The API, worker and receiver run as a non-root user with a read-only root filesystem, all capabilities dropped, `no-new-privileges`, and memory, CPU and PID limits. PostgreSQL keeps only the capabilities its entrypoint needs. Base images are pinned by digest; Debian security fixes for zlib and zstd that are newer than the pinned image are applied at build time. |
| Supply chain | CI runs gitleaks, `pip-audit`, `npm audit` and a Trivy image scan (HIGH and CRITICAL with a fix available fail the build). Dependencies are locked (`uv.lock`, `package-lock.json`). `.env` is gitignored and `.dockerignore` keeps it out of the images. |

Settings that matter when the service is live: `DEMO_MODE=true`, `TRUST_CF_CONNECTING_IP=true` (only when the API
is reachable solely through the tunnel; otherwise every visitor shares one bucket, or the header can be forged),
and strong random values for `OPERATOR_API_KEY`, `SIGNING_SECRET` and the database password (`make init`
generates them).

## Findings from the pre-launch self-review

The stack was started as it will run live and probed from the outside (black box), then re-checked with the source
open: routes and methods, the operator key, demo tokens, the receiver signature check, quota spoofing, parallel
bursts, malformed and oversized JSON, slow and chunked bodies, error bodies, logs, containers, and dependency and
image scans. Everything below was fixed and has a regression test where it can be tested in the unit suite.

| Severity | Finding | Fix |
| --- | --- | --- |
| Medium | One client could hold almost all of the server's concurrent request slots with stalled bodies, so other visitors received `503` for the duration of the body timeout. | At most 8 requests in flight per client, answered with `429` before the body is read. |
| Medium | Wrong operator keys were not throttled, so a weak key could be guessed online. | Failed attempts are limited per client (10 per minute); a locked-out client is rejected even with the right key. |
| Medium | The base image shipped two HIGH vulnerabilities (zlib and zstd libraries) that already had Debian fixes. | The build applies the Debian security updates for those packages; the Trivy scan is clean. |
| Low | The example receiver answered `500` to an oversized timestamp header or a signed envelope whose `id` was not a string. | Both are rejected with `401` / `422`; timestamps must be plain ASCII digits. |
| Low | The example receiver used the first of several duplicate signature or timestamp headers. | Duplicates are rejected. |
| Low | A NUL character in `event_type` produced a `503` database error instead of a validation error. | Rejected with `422`. |
| Low | The example receiver served API documentation on the internal network. | Documentation routes removed. |
| Low | Responses carried a `Server: uvicorn` header. | The header is suppressed. |

## Accepted risks

- **No header-read deadline or header size cap at the origin.** Uvicorn waits for the rest of a partial request
  head and accepts long headers. Cloudflare terminates client connections and enforces its own header limits and
  timeouts, and the origin is reachable only through the tunnel.
- **A distributed client can use up the shared sandbox budget** (30 runs per minute, 100 unfinished, 1,000 per
  day) and delay other visitors' sandbox runs. The global caps are deliberate: they bound worker and database
  load. The operator API has its own path and is unaffected; a Cloudflare rate-limiting rule sits in front.
- **`/docs` loads Swagger UI from `cdn.jsdelivr.net`.** The relaxed content security policy applies to `/docs`
  only, and that page holds no secrets or sessions.
- **`GET /health/worker` reports the last heartbeat time**, which the demo page uses to show worker status.
- **Failed-key counters live in memory** and reset when the API restarts; a restart does not weaken the key itself.

## Reporting a vulnerability

Please report security problems privately to the repository owner rather than posting details publicly
(GitHub private vulnerability reporting, or the contact on the owner's profile). Include what you found,
how to reproduce it and the impact. Reports are answered on a best-effort basis.
