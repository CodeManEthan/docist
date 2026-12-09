# Deploying Docist

Docist's dev server (`python app.py`) is for localhost only. For anything
reachable by other people, run gunicorn behind a reverse proxy, set a secret
key, and use a real database. This document is the complete recipe.

## The short version

```bash
DOCIST_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')" \
DOCIST_COOKIE_SECURE=1 \
DOCIST_TRUSTED_PROXIES=1 \
./run.sh prod
```

That starts gunicorn on `127.0.0.1:5010` with `--preload`, debug off, rate
limiting and daily limits active, and accounts stored in SQLite under
`instance/`. Put nginx (or Caddy) in front for TLS. For more than one host or
a disposable disk, point `DATABASE_URL` at Postgres.

## How access works

There is no shared password. Every tool page works without an account:

- **Anonymous visitors** get `DOCIST_LIMIT_ANON` operations a day (default
  10), counted per client IP. The IP is stored only as a keyed hash.
- **Accounts** sign up with email and password at `/signup`. An account
  counts as a guest (same IP allowance, same count) until its email is
  verified. Verified free accounts get `DOCIST_LIMIT_FREE` a day (default 50).
  Any plan other than `free` gets `DOCIST_LIMIT_PAID` (default 0, unlimited).
- **One operation** is one successful tool POST or `/api/v1` call. Failed
  requests and page thumbnails cost nothing. The day is the UTC date. At the
  limit the request gets a JSON 429 with a `Retry-After` until midnight UTC.
- **The REST API** needs a per-user key, created on `/account` by a verified
  user. Keys are stored hashed and shown once. Set `DOCIST_API_ANONYMOUS=1` to
  let keyless calls through, metered as anonymous.
- **Results** are bound to whoever made them: `/download` serves a result only
  to the browser session or signed-in user that produced it.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///docist.db` (in `instance/`) | Where accounts, keys and usage live. On Railway paste the Postgres add-on's `postgres://…` URL; `postgres://` and `postgresql://` are rewritten to the psycopg 3 driver. |
| `DOCIST_SECRET_KEY` | persisted in `instance/secret_key` | Signs sessions, and keys the anonymous IP hashes and result owner tags. **Required in production.** Without it the key is generated once into `instance/secret_key`, which survives restarts on a persistent disk but not a fresh container. |
| `DOCIST_COOKIE_SECURE` | off | Set to `1` whenever you serve over HTTPS, so session cookies are `Secure`. **Required in production**: the cookie now carries real logins. |
| `DOCIST_TRUSTED_PROXIES` | `2` if `RAILWAY_ENVIRONMENT` is set, else `0` | Reverse-proxy hops to trust for `X-Forwarded-For` / `X-Forwarded-Proto`. `1` behind one proxy (nginx). `2` on Railway, whose edge sends `<client>, <internal proxy>`. Leave `0` when nothing is in front. |
| `DOCIST_LIMIT_ANON` | `10` | Daily operations for anonymous visitors and unverified accounts. |
| `DOCIST_LIMIT_FREE` | `50` | Daily operations for verified free accounts. |
| `DOCIST_LIMIT_PAID` | `0` | Daily operations for any plan other than `free`; `0` means unlimited. |
| `DOCIST_API_ANONYMOUS` | `0` | `1` lets `/api/v1` POSTs run without a key (metered as anonymous). |
| `DOCIST_BASE_URL` | *(unset)* | Public origin, e.g. `https://docist.example`: links in emails, canonical URLs, the sitemap and robots.txt, and billing return links. Required by the `smtp` and `resend` backends. Unset, pages use the request's host. |
| `DOCIST_EMAIL_BACKEND` | `console` | `console` (log the email), `smtp` or `resend`. |
| `DOCIST_EMAIL_FROM` | `Docist <no-reply@localhost>` | Sender address. |
| `DOCIST_SMTP_HOST` / `_PORT` / `_USER` / `_PASSWORD` | — / `587` / — / — | SMTP backend. |
| `DOCIST_SMTP_TLS` | `starttls` | `starttls`, `ssl` or `none`. |
| `DOCIST_RESEND_API_KEY` | — | Resend backend. |
| `DOCIST_HOST` | `127.0.0.1` | Dev-server bind address (`app.py` only; gunicorn takes `--bind`). |
| `DOCIST_PORT` | `5010` | Port for both `run.sh` modes. |
| `DOCIST_MAX_UPLOAD_MB` | `50` | Request-body cap in MiB for anonymous visitors and free accounts; oversized uploads get a JSON 413 (`code: upload_too_large`). |
| `DOCIST_MAX_UPLOAD_MB_PAID` | `90` | Request-body cap in MiB for paid accounts on Merge and Convert (browser and API). There only PDFs, and Word files the Word engine renders, may be over `DOCIST_MAX_UPLOAD_MB`; every other file, and every other tool, keeps the free cap. Keep it at least 5 MB under any proxy's own body cap: Cloudflare passes at most 100 MB per request on its Free and Pro plans, and a body over that gets Cloudflare's HTML page, not Docist's. |
| `DOCIST_RENDER_BUDGET` | `90` | Seconds from the start of a request by which all work on its uploads must end, upload time included (every tool, not only the Word engine). Keep it 30 s inside gunicorn's `--timeout`. |
| `DOCIST_OFFICE_TIMEOUT` | `60` | Seconds one LibreOffice conversion may run. 15 s of the render budget are kept for the reflow fallback, and a call with under 10 s left isn't started. |
| `DOCIST_OFFICE_MEM_MB` | `1536` | Address-space cap (`RLIMIT_AS`) for each LibreOffice process, in MiB. A conversion over it fails and the file is re-flowed instead. |
| `DOCIST_OCR_MAX_LANGS` | `2` | How many OCR languages one request may name (`eng+spa` is two). Each extra language costs about 15 MB per Tesseract process; re-check the memory budget before raising it. |
| `DOCIST_OCR_JOBS` | `2` | Tesseract processes OCRmyPDF runs at once for one Page Tools OCR request. `1` halves OCR's peak memory again on a small box. |
| `DOCIST_RATE_LIMIT` | `30` | POST requests allowed per window, per client IP. |
| `DOCIST_RATE_WINDOW` | `60` | Rate-limit window in seconds. |
| `DOCIST_OUTPUT_MAX_AGE_MINUTES` | `1440` | Results in `output/` older than this are pruned automatically (check runs at most every 5 minutes, piggybacked on requests). |
| `DOCIST_STAGING_TTL_MINUTES` | `120` | A file staged in the Packet Builder is deleted this long after its last use. An open Packet Builder tab keeps renewing the files it holds. |
| `DOCIST_STAGING_MAX_HOURS` | `24` | A staged file is deleted this long after it was added, however often it is renewed. |
| `DOCIST_COMMIT` | *(unset)* | The deployed commit. `/healthz` reports its first 12 characters as `commit`; when it is unset, Railway's `RAILWAY_GIT_COMMIT_SHA` is used, and with neither `commit` is `null`. Set it where the platform doesn't, e.g. `DOCIST_COMMIT=$(git rev-parse HEAD)` when you start the server. |
| `FLASK_DEBUG` | off | Dev server debugger/reloader. **Never set in production**: the Werkzeug debugger is remote code execution for anyone who can reach it. |

Settings for the landing page, the legal pages, the old-data cleanup and
billing are in [Launch settings](#launch-settings) below.

### Launch settings

Every setting added with the landing page, pricing and billing, the privacy,
terms and refunds pages, and the old-data cleanup, in one place. Each one is
read once at start; change it and restart. The safe defaults keep today's
site: no landing page, billing off, the legal pages marked as drafts.

| Variable | Default | Purpose |
|---|---|---|
| `DOCIST_LANDING` | `0` (off) | `1` serves the landing page at `/`. The Merge & Convert page is at `/merge` either way, and also at `/` while this is off. |
| `DOCIST_LANDING_HERO` | `still-1` | The picture at the top of the landing page: `still-1`, `still-2`, `still-3`, `clip` (a looping clip, poster only for visitors who prefer reduced motion) or `none` (the drawn before-and-after figure). An unknown value falls back to `still-1`. |
| `DOCIST_MAKER` | *(unset)* | The landing page's "made by" name. Unset, the page shows `[maker name]`. |
| `DOCIST_CONTACT_EMAIL` | *(unset)* | The one contact address: `/privacy`, `/terms`, `/refunds` (questions, refunds, deletion requests from people who can't sign in) and the landing page. Unset, each page shows a visible placeholder instead. |
| `DOCIST_REFUND_DAYS` | `14` | The refund window `/refunds`, `/terms` and `/pricing` state: a full refund within this many days of a charge, on request, and no partial refunds after it. A value under 1 falls back to 14. |
| `DOCIST_LEGAL_DRAFT` | on | While on, `/terms` and `/refunds` open with "Draft, not yet in effect." Set it to `0` to publish them: the line is dropped and each page shows `DOCIST_LEGAL_EFFECTIVE_DATE` instead. |
| `DOCIST_LEGAL_EFFECTIVE_DATE` | *(unset)* | The effective date `/terms` and `/refunds` show once `DOCIST_LEGAL_DRAFT` is off, printed as written (e.g. `1 January 2027`). Unset, the pages show a visible placeholder. |
| `DOCIST_DATA_RETENTION_DAYS` | `90` | Daily usage rows, used or expired email tokens and API keys revoked more than this many days ago are deleted (hourly, piggybacked on requests; or by hand with `flask --app app cleanup-data`). `0` keeps them forever. Active keys, live tokens, subscriptions and user rows are never touched; deleting an account removes those. `/privacy` states the number. A negative or non-numeric value logs a warning and falls back to `90`. |
| `POLAR_ACCESS_TOKEN` | *(unset)* | Polar organization access token, **sandbox** (scopes `checkouts:write`, `customer_sessions:write`, `subscriptions:write`). Billing is off until this, `POLAR_PRODUCT_ID` and `POLAR_WEBHOOK_SECRET` are all set. See [Billing (Polar sandbox)](#billing-polar-sandbox). |
| `POLAR_PRODUCT_ID` | *(unset)* | The id of the one paid product: $4, recurring monthly. |
| `POLAR_WEBHOOK_SECRET` | *(unset)* | The secret Polar shows for the webhook endpoint. Signs deliveries to `/billing/webhook`; without it that endpoint answers 404. |
| `POLAR_SERVER` | `sandbox` | Only `sandbox` (`https://sandbox-api.polar.sh`) is supported. Any other value turns billing off and logs a warning. |
| `DOCIST_PRICE_MONTHLY` | `$4` | The price `/pricing` and the landing page's paid card show. Display only: Polar charges what the product says, so keep the two equal. While billing is off the landing card says "Coming soon" instead. |

`DOCIST_BASE_URL` (in the table above) is not new, but it now also sets the
origin of every canonical and Open Graph URL, the sitemap, robots.txt, the
API page's and landing page's curl examples, and the billing return links.
Unset, those use the host each request came in on.

### The Word engine

Paid accounts' Word files are rendered by LibreOffice Writer (installed in
the image), which keeps each document's own layout and page size; everyone
else gets the reflow onto Letter or A4. Each conversion runs in its own
process group on a fresh, locked-down profile and makes no network request:
remote images and linked templates in a `.docx` are dropped, images stored
inside the file are kept. A Word file must pass an archive-expansion check
(entry count, each entry's and the total uncompressed size, compression ratio)
before LibreOffice or the reflow opens it; one that fails is refused. If
LibreOffice can't convert a file in time, the file is re-flowed and the user is
told, unless it is over `DOCIST_MAX_UPLOAD_MB`, in which case the request fails. The process group is killed on every
exit the worker sees. If the worker itself is `SIGKILL`ed (gunicorn after a
failed graceful abort, the kernel's OOM killer, or `docker stop` past its
grace period), a spinning LibreOffice is stopped by its CPU limit (three times
the call's timeout), and an idle one lives until the container restarts.

`DOCIST_PASSWORD` and `DOCIST_PUBLIC_DEMO` are gone. If `DOCIST_PASSWORD` is
still set, the app logs a warning at startup and ignores it.

## Disk: results and the Packet Builder's staging

Docist writes to three directories, all gitignored: `instance/` next to
`app.py`, and `output/` and `staging/` in the directory the server starts in
(the checkout with `run.sh`, `/app` in the image).

- `instance/` holds the SQLite database (when `DATABASE_URL` is unset) and
  the generated secret key. Back it up.
- `output/` holds finished results until `DOCIST_OUTPUT_MAX_AGE_MINUTES`
  (24 hours by default).
- `staging/` holds the Packet Builder's staged files: each added file as a
  PDF, its cached page thumbnails and a small `meta.json`. The upload itself
  is never kept. A staged file is deleted `DOCIST_STAGING_TTL_MINUTES` after
  its last use or `DOCIST_STAGING_MAX_HOURS` after it was added, whichever
  comes first.

Both `output/` and `staging/` are cleaned by janitors that run at most every
5 minutes, on the back of incoming requests, so an idle server cleans up on
its next request. The staging janitor also clears temp directories a crash
left behind (after an hour) and rebuilds its byte ledger from what is on
disk.

What to watch:

- **`staging/` size.** It is capped at 4 GB in all and 200 MB or 100 files
  per visitor, counted per verified account or else per client IP (the
  constants at the top of `utils/staging.py`). At the global cap new files
  are refused with "Docist is busy, try again later."; at a visitor's cap
  that visitor is told their staging limit. Size the disk for
  4 GB of staging plus a day of results, or lower the caps.
- **`output/` size.** It has no cap beyond the age limit; a busy day's
  results all sit there for 24 hours.
- **Ephemeral disks.** On Railway without a volume, a redeploy empties both.
  A Packet Builder draft restored after that shows its files as expired and
  asks for them again; results already offered for download are gone.

## Accounts and email

### Database

Tables are created at startup (`db.create_all()`); existing tables are never
altered. Every gunicorn launcher (`./run.sh prod`, the Dockerfile,
`units/docist.service`) passes `--preload`, so the app is imported once in
the master: the secret key is resolved and the schema created before the
workers fork.

- **Locally / one box:** leave `DATABASE_URL` unset. SQLite lives in
  `instance/docist.db` next to `instance/secret_key`. Back up `instance/`.
- **Railway:** add the Postgres add-on and set `DATABASE_URL` to its URL
  (`${{Postgres.DATABASE_URL}}`). **SQLite on Railway is ephemeral**: without a
  volume, every deploy starts with an empty database and nobody's account
  survives.

**Old rows.** Usage rows, used or expired email tokens and revoked API keys
older than `DOCIST_DATA_RETENTION_DAYS` (90 by default) are deleted at most
once an hour per worker, on the back of incoming requests, the same way the
`output/` and `staging/` janitors run. Several workers may run it close
together; that is safe, and a failure is logged without affecting the
request. To run it by hand, or to see what it would remove:

```bash
flask --app app cleanup-data --dry-run   # count only
flask --app app cleanup-data             # delete, and print the counts
```

### Railway checklist

| Variable | Value |
|---|---|
| `DATABASE_URL` | the Postgres add-on's URL |
| `DOCIST_SECRET_KEY` | 64 hex chars, generated once and kept (a new key signs everyone out) |
| `DOCIST_COOKIE_SECURE` | `1` |
| `DOCIST_TRUSTED_PROXIES` | `2` (the default when `RAILWAY_ENVIRONMENT` is set) |
| `DOCIST_BASE_URL` | the public `https://…` origin |
| `DOCIST_EMAIL_BACKEND` and its settings | see below |
| `DOCIST_PASSWORD`, `DOCIST_PUBLIC_DEMO` | removed (left over from the old password gate) |

`/healthz` reports the deployed commit from `RAILWAY_GIT_COMMIT_SHA`, which
Railway sets on deploys from GitHub; set `DOCIST_COMMIT` only for a deploy
that doesn't carry it.

`railway.json` sets `drainingSeconds` to 35: Railway waits that long between
SIGTERM and SIGKILL, a little over gunicorn's 30 s graceful timeout, so
requests in flight can finish.

The public demo also sets these, to open the tools and the API to guests and
send real verification email:

| Variable | Value |
|---|---|
| `DOCIST_LIMIT_ANON` | `30` |
| `DOCIST_API_ANONYMOUS` | `1` |
| `DOCIST_EMAIL_BACKEND` | `resend` |
| `DOCIST_RESEND_API_KEY` | an API key from your Resend account |
| `DOCIST_EMAIL_FROM` | an address at a domain you've verified in Resend, e.g. `Docist <no-reply@your-domain>` |

Resend sends only from a verified domain: add the DNS records Resend lists
for it at your DNS host, and wait for Resend to show the domain as verified
before the first signup.

The app logs a startup warning when `DATABASE_URL` is set but
`DOCIST_SECRET_KEY` is not, and when `DATABASE_URL` is set but
`DOCIST_TRUSTED_PROXIES` is `0` (behind a proxy that would put every
anonymous visitor on the proxy's IP and one shared allowance). On Railway the
header arrives as `X-Forwarded-For: <client>, <internal proxy>`: the edge drops
any `X-Forwarded-For` the client sent, and the internal proxy (one of a few
addresses) is also the socket peer. Trusting one hop there would count every
guest as one of those proxies, so the client is two hops back. After the first
deploy, make a few keyless API calls from one address: `X-Docist-Usage-Remaining`
should fall by one each time.

### Email sender

Verification and password-reset emails go through `DOCIST_EMAIL_BACKEND`:

- `console` (default) logs each email, links included, at WARNING. Fine for
  development; in production it means no one receives mail.
- `smtp` uses `DOCIST_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD` and
  `DOCIST_SMTP_TLS`.
- `resend` posts to the Resend API with `DOCIST_RESEND_API_KEY`.

Links in emails are built only from `DOCIST_BASE_URL`, never from the
request's Host header; `smtp` and `resend` refuse to send without it. A failed
send never fails the signup.

Until a real sender is configured, new accounts stay unverified and run on
guest limits, and the account page says so. Verify a user by hand:

```bash
flask --app app verify-user someone@example.com
```

### Plans

Billing (below) moves accounts between `free` and `monthly`. An operator can
still grant a plan from the command line; any value other than `free` counts
as paid (unlimited by default), and billing never changes a plan other than
`free` or `monthly`:

```bash
flask --app app set-plan someone@example.com monthly
flask --app app set-plan someone@example.com free
```

### Deleting an account

A signed-in user deletes their own account at the bottom of `/account`, by
typing their password again. Wrong passwords count against the sign-in
throttles. For a request that arrives by email, run the same code path:

```bash
flask --app app delete-user someone@example.com          # asks to confirm
flask --app app delete-user someone@example.com --yes
```

In order, it:

1. Revokes a subscription that has not ended at Polar
   (`subscriptions.revoke`, immediate). If billing is off, or Polar can't be
   reached or refuses, **nothing is deleted**: the page says so and the
   command exits non-zero. `--skip-billing` (command only) deletes anyway and
   prints the subscription id to cancel in the Polar dashboard yourself.
2. Deletes, in one transaction, the `users` row, its `api_keys`,
   `email_tokens`, `usage` rows (`u:<id>`) and `billing_subscriptions` row.
   Every session ends with the row, and every API key with its row.
3. Removes the user's results in `output/` and Packet Builder files in
   `staging/`, then sends one plain email saying the account is deleted. A
   failed send doesn't undo anything.

What stays, and why, is in `docs/DATA.md`. The address can sign up again as
a new account. Run the command where the app's `output/` and `staging/`
folders are (on Railway, inside the service), or the files are left to age
out on their own.

### Billing (Polar sandbox)

One paid plan, $4 a month, monthly only, with Polar as merchant of record.
Sandbox only for now: nothing here can take a real payment.

1. In the Polar **sandbox** dashboard (sandbox.polar.sh), create a product:
   recurring, monthly, $4. Copy its id into `POLAR_PRODUCT_ID`.
2. Create an organization access token with `checkouts:write`,
   `customer_sessions:write` and `subscriptions:write` (account deletion
   revokes the subscription); set it as `POLAR_ACCESS_TOKEN`.
3. Add a webhook endpoint `https://<your host>/billing/webhook`, format
   **Raw**, with the `subscription.*` events (at least `created`, `updated`,
   `active`, `canceled`, `uncanceled`, `past_due`, `revoked`). Set its
   secret as `POLAR_WEBHOOK_SECRET`.
4. Set `DOCIST_BASE_URL` so the return links point at the public host
   (otherwise they are built from the request).

How it behaves:

- `/pricing` shows Free and Monthly. With the variables unset, the paid card
  (and the landing page's) says "Coming soon"; set, the landing card shows
  `DOCIST_PRICE_MONTHLY` and links to `/pricing`. The subscribe button is for signed-in, verified users.
- Checkout sends the user to Polar with `external_customer_id` = their user
  id and returns them to `/account?checkout_id=…`. That return only shows a
  "being confirmed" note; **only a signed webhook changes the plan.**
- `/billing/webhook` checks the Standard Webhooks signature over the raw body
  (403 if wrong, or if the timestamp is more than 5 minutes off), ignores a
  `webhook-id` it has already processed, and ignores an event older than the
  newest one applied for that user (Polar does not guarantee order). A
  running subscription (`active`, `uncanceled`, or `canceled` at period end)
  means `monthly`; `revoked` means `free`; `past_due` keeps the plan and the
  account page says "payment failed: update your card".
- `/account` shows "renews on", "ends on" or "payment failed", and a
  **Manage billing** button that opens a fresh Polar customer-portal session.
- State lives in two tables `db.create_all` creates on start:
  `billing_subscriptions` (one row per user) and `billing_webhook_events`
  (processed ids). `users` is unchanged.
- The webhook shares the per-IP POST rate limit (`DOCIST_RATE_LIMIT`). A
  delivery refused with 429 is retried by Polar.
- Deleting an account (below) revokes a live subscription at Polar first,
  immediately rather than at the period's end. The `subscription.revoked`
  Polar sends afterwards finds no user and is answered 202 `ignored`.

To try a delivery by hand, sign a payload with `utils.billing.sign(body,
secret, webhook_id, timestamp)` and POST it with the `webhook-id`,
`webhook-timestamp` and `webhook-signature` headers; `tests/backend/test_billing.py`
builds sample payloads this way.

## What the hardening gives you

- **Accounts** — email and password (scrypt hashes via Werkzeug), signed
  session cookie (`HttpOnly`, `SameSite=Lax`, `Secure` with
  `DOCIST_COOKIE_SECURE=1`), 30-day sessions. Changing or resetting the
  password, or "sign out everywhere", ends every other session. A password
  reset also revokes every API key. Login, signup, forgot-password and
  resend-verification are throttled per IP (and per email for login and
  forgot); account deletion shares the login throttles. Users can delete
  their own account from `/account`.
- **CSRF** — every POST outside `/api/v1` needs the session's CSRF token, as a
  hidden form field or the `X-CSRF-Token` header (`static/csrf.js` adds it to
  the tool pages' `fetch()` calls). `/api/v1` ignores the cookie, so there is
  nothing to forge there.
- **Daily limits** — per IP for anonymous use, per account once verified,
  stored in the database so they are exact across workers.
- **Download safety** — `/download` serves only plain filenames that exist
  inside `output/`; traversal attempts are rejected.
- **Upload validation** — file content is sniffed against the claimed
  extension (magic bytes for binary formats, binary-content rejection for
  text formats) before any converter touches it.
- **Isolated storage** — every request processes uploads in its own
  temporary directory; nothing persists except the result in `output/`,
  which is pruned on a timer. Each result's name starts with an owner tag (an
  HMAC of the signed-in user or the anonymous browser session) and a random
  128-bit key. `/download` answers 404 unless the tag is the asker's, so a
  leaked or guessed result URL is useless to anyone else.
- **No external fetches while rendering** — HTML, Markdown and DOCX are
  rendered with a link callback that only allows inline `data:` URIs, so an
  uploaded document cannot make the server request URLs or read local files.
- **Per-request jobs** — every tool's work on an upload runs in a child
  process forked for the request (`pdf_ops/jobs.py`), with each process
  capped at 768 MiB of data above where it started and 200 MB per file it
  writes, and killed with its process group at the render budget. A file
  that needs more gets a 400 that says which limit it hit. At start one
  canary job checks that the memory cap works on this kernel; if it doesn't,
  the log says so and `/healthz` reports `"job_limits": false` (jobs still
  run, without the memory cap). Other limits: 36 megapixels per image frame
  or rendered page, 1,000 parts per split, 2,000,000 spreadsheet cells per
  request, a 4 MiB zip central directory, and 1 MiB per form text field.
  They are constants in `pdf_ops/limits.py`.
- **Rate limiting** — sliding-window per-IP limit on POSTs (the endpoints
  that do real work, `/login` included), on top of the daily limits. Note:
  the limiter is per-process, so with N gunicorn workers the effective ceiling
  is N × limit. Keep workers low (2 is plenty) or enforce limits at the proxy
  for exact caps.

## nginx reverse proxy

```nginx
server {
    listen 443 ssl;
    server_name docist.example.com;

    # ssl_certificate ...; ssl_certificate_key ...;   (e.g. via certbot)

    client_max_body_size 100m;         # slightly above DOCIST_MAX_UPLOAD_MB_PAID

    location / {
        proxy_pass http://127.0.0.1:5010;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;       # OCR jobs can be slow
    }
}
```

Note on client IPs: the rate limiter and the anonymous allowance key on the
client IP. Behind one proxy, set `DOCIST_TRUSTED_PROXIES=1` so the app takes
the last `X-Forwarded-For` hop (the one nginx appended) and ignores anything
a client prepended. With two proxies in a chain, set `2`. Without a proxy,
leave it `0`: trusting the header with nothing in front lets any client pick
its own IP.

## systemd unit

`/etc/systemd/system/docist.service`:

```ini
[Unit]
Description=Docist PDF toolkit
After=network.target

[Service]
User=docist
WorkingDirectory=/opt/docist
Environment=DOCIST_SECRET_KEY=change-me-64-hex-chars
Environment=DOCIST_COOKIE_SECURE=1
Environment=DOCIST_TRUSTED_PROXIES=1
ExecStart=/opt/docist/.venv/bin/gunicorn --preload --workers 2 --timeout 120 \
    --bind 127.0.0.1:5010 app:app
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now docist
curl -s http://127.0.0.1:5010/healthz   # {"status": "ok", "job_limits": true, "commit": null}
```

The checked-in `units/docist.service` is a user unit for a loopback-only
install; it reads settings from a gitignored `.env` instead.

## System packages (optional, for OCR)

```bash
# Fedora
sudo dnf install tesseract ghostscript
# Debian/Ubuntu
sudo apt install tesseract-ocr ghostscript
```

## Honest limitations to keep in mind

- PDF password protection uses AES-256 (`/V 5 /R 6`), which pypdf provides
  via the `cryptography` package in `requirements.txt` — keep that dependency
  installed or protecting a PDF will fail. Unlocking still accepts legacy
  RC4-40/RC4-128/AES-128 files created elsewhere. The encryption is only ever
  as good as the password the user picks, so it is still not a place to put
  real secrets.
- **The operation count is unweighted.** A 50-page OCR run costs the same one
  operation as a two-page merge.
- **Some work is free.** Failed operations (including a 120 s OCR timeout)
  and page thumbnails cost no operations; only the per-IP POST limiter bounds
  them.
- **Throttles and the rate limiter are in memory, per worker** (so double the
  stated numbers with 2 workers), and a restart clears them. The daily limits
  are exact because they live in the database. Concurrent requests right at
  the limit can overshoot by at most the number of workers.
- **The per-email login throttle can lock a victim out** for 15 minutes if
  someone else keeps failing on their address.
- **No migrations.** `create_all` only adds missing tables; the first column
  added to an existing table needs Flask-Migrate or hand-written SQL.
- **No pruning of usage rows or used email tokens** yet. They are tiny.
- **A lost secret key signs everyone out** and orphans every stored result.
  Without `DOCIST_SECRET_KEY`, a Railway redeploy does exactly that.
- **Results are not carried over** when an anonymous visitor signs in; they
  stay tied to the old session until they age out.
- No billing, admin UI, or OAuth. Plans are set with `flask set-plan`.
