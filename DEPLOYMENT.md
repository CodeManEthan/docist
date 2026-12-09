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
| `DOCIST_BASE_URL` | *(unset)* | The site's one public origin, e.g. `https://docist.example`: links in emails, billing's return links, every public page's canonical and Open Graph URLs, `/sitemap.xml`, `/robots.txt` and the `/api` page's curl examples. Required by the `smtp` and `resend` backends, and by billing; when it is unset the page tags, sitemap, robots.txt and curl examples use the host the request came in on. Must be an origin with no path: `https://host[:port]`, or `http://` only for `localhost`, `127.0.0.1` or `[::1]`. A trailing slash is dropped; any other value is ignored with a warning in the log, as if unset. |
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

Settings added for the launch are in [Launch settings](#launch-settings) below.

### Launch settings

Every setting added for the launch, in one place; `app.py`'s docstring lists
the same ones. Each is read once at start: change it and restart. The
defaults keep the site as it is, the legal pages marked as drafts, and billing,
the landing page and the remote connector off, with one exception: the cleanup
of old records is on at 90 days, so the first deploy that has it deletes rows
past that age within the hour.

| Variable | Default | Purpose |
|---|---|---|
| `DOCIST_CONTACT_EMAIL` | *(unset)* | The one contact address `/privacy`, `/terms` and `/refunds` give, for questions, refunds and account removal. Unset, each page shows `[contact address not set]` instead, and startup logs a warning naming this setting. |
| `DOCIST_LEGAL_DRAFT` | on | While on, `/privacy`, `/terms` and `/refunds` open with "Draft, not yet in effect.", say "(draft)" in their titles, carry `<meta name="robots" content="noindex">` and are kept out of any sitemap. No page links to them. Set it to `0` to publish them: each then shows `DOCIST_LEGAL_EFFECTIVE_DATE` instead. |
| `DOCIST_LEGAL_EFFECTIVE_DATE` | *(unset)* | The date the three pages show once `DOCIST_LEGAL_DRAFT` is off, printed as written (e.g. `1 January 2027`). Unset, the pages show `[effective date not set]`. |
| `DOCIST_POLAR_ACCESS_TOKEN` | *(unset)* | Polar organization access token for the environment `DOCIST_POLAR_SERVER` names, with the scopes `customers:read`, `customers:write`, `checkouts:write`, `customer_sessions:write` and `subscriptions:write`. Billing is on only when this, `DOCIST_POLAR_PRODUCT_ID`, `DOCIST_POLAR_WEBHOOK_SECRET` and `DOCIST_BASE_URL` are all set. See [Billing (Polar)](#billing-polar). |
| `DOCIST_POLAR_PRODUCT_ID` | *(unset)* | The id of the one paid product: recurring, monthly, $4. It also scopes the webhook: a subscription event for any other product in the Polar organization is ignored. |
| `DOCIST_POLAR_WEBHOOK_SECRET` | *(unset)* | The secret Polar shows for the webhook endpoint `<DOCIST_BASE_URL>/billing/webhook`. Without it the endpoint answers 404. |
| `DOCIST_POLAR_SERVER` | `sandbox` | `sandbox` (`https://sandbox-api.polar.sh`, test cards) or `production` (`https://api.polar.sh`, real payments). Any other value keeps billing off and logs a warning. The sandbox runs only on a test copy, never on the public site: with it on, a test card buys a paid plan, and startup logs a warning saying so. |
| `DOCIST_PRICE_MONTHLY` | `$4` | The price `/pricing` shows while billing is on. Display only: Polar charges what the product says, so keep the two equal. While billing is off no price is shown. |
| `DOCIST_DATA_RETENTION_DAYS` | `90` | Daily usage rows, used or expired email tokens, and API keys revoked more than this many days ago are deleted, at most once an hour per worker on the back of incoming requests (see [Old rows](#old-rows)). `0` turns the cleanup off and keeps them forever. Active keys, live tokens and user rows are never touched. `/privacy` states the number, or says the cleanup is off. A negative or non-numeric value logs a warning and falls back to `90`. |
| `DOCIST_LANDING` | off | `1` serves the landing page at `/`, and Merge & Convert moves to `/merge`. Off, `/` is Merge & Convert as before, `/merge` serves the same page with `/` as its canonical address, and only `/` is in the sitemap; on, both are. The nav's Merge link, the footer's Walkthrough link and the walkthrough follow the merge page. |
| `DOCIST_MAKER` | *(unset)* | The name in the landing page's "Docist is made by …" clause. Unset, the clause is left out. |
| `DOCIST_LANDING_HERO` | `still-1` | The picture at the top of the landing page: `still-1` (the Packet Builder with four files in order), `still-2` (the finished packet in a PDF viewer), `still-3` (a close crop of the file cards), `clip` (a looping clip of a packet being built; visitors who prefer reduced motion get it paused on a frame with the files in order, with controls) or `none` (the drawn before-and-after figure). An unknown value falls back to `still-1`. To compare them, run the app with `FLASK_DEBUG=1` and open `/landing/hero-preview`. |
| `DOCIST_MCP_REMOTE` | off | The remote connector that lets an AI assistant's app sign in to a Docist account, with Docist as its own OAuth sign-in server. On only when `DOCIST_BASE_URL` is also set to a usable origin, which becomes the sign-in's issuer; read once at start. While it is off, or `DOCIST_BASE_URL` is missing, every connector address (`/mcp`, `/oauth/…`, `/.well-known/oauth-…`, `/files`, `/connect`, `/account/apps/…`) is the ordinary 404 and the start log says which is missing. Its sign-in tables (`oauth_clients`, `oauth_grants`, `oauth_codes`, `oauth_tokens`) and its `/files` store (the `connector_files` table and the `files/` folder) exist either way and stay empty while it is off. Its MCP endpoint `/mcp` takes only the connector's own access tokens (never the session cookie or an API key); each tool call runs the real `/api/v1` operation as the signed-in account, so it costs and is limited exactly as an API call, one call per account at a time, and its result is kept in that account's `/files`. Leave it off until the checks listed for turning it on are done. |
| `DOCIST_MCP_URL` | `DOCIST_BASE_URL` + `/mcp` | The connector's MCP endpoint, the one address every connector token is bound to. An https address ending in `/mcp` (http only on localhost), such as `https://mcp.docist.app/mcp`; read once at start. On a host of its own, point that host at this same service: `/mcp` and its metadata then answer only on that host, and the sign-in only on `DOCIST_BASE_URL`'s. A value that isn't usable keeps the connector off and the start log says so. Changing it later disconnects every connected app, since their tokens name the old address. |

The refund window is not a setting: it is 14 days, a constant in
`routes/legal.py`, so the published refund rule changes only with the code.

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

## Disk: results, the Packet Builder's staging and the connector's files

Docist writes to four directories, all gitignored: `instance/` next to
`app.py`, and `output/`, `staging/` and `files/` in the directory the server
starts in (the checkout with `run.sh`, `/app` in the image).

- `instance/` holds the SQLite database (when `DATABASE_URL` is unset) and
  the generated secret key. Back it up.
- `output/` holds finished results until `DOCIST_OUTPUT_MAX_AGE_MINUTES`
  (24 hours by default).
- `staging/` holds the Packet Builder's staged files: each added file as a
  PDF, its cached page thumbnails and a small `meta.json`. The upload itself
  is never kept. A staged file is deleted `DOCIST_STAGING_TTL_MINUTES` after
  its last use or `DOCIST_STAGING_MAX_HOURS` after it was added, whichever
  comes first.
- `files/` holds the remote connector's `/files` store, empty while
  `DOCIST_MCP_REMOTE` is off: what a person uploads there for their
  assistant and the results its tools make, each named by a random id and
  kept `DOCIST_OUTPUT_MAX_AGE_MINUTES`. It is capped at 4 GB in all and 50
  files or 500 MB per account (the constants at the top of
  `mcp_remote/files.py`).

`output/`, `staging/` and `files/` are cleaned by janitors that run at most
every 5 minutes, on the back of incoming requests, so an idle server cleans
up on its next request. The `files/` janitor also removes any file no row
names once it is 15 minutes old. The staging janitor also clears temp directories a crash
left behind (after an hour) and rebuilds its byte ledger from what is on
disk.

What to watch:

- **`staging/` size.** It is capped at 4 GB in all and 200 MB or 100 files
  per visitor, counted per verified account or else per client IP (the
  constants at the top of `utils/staging.py`). At the global cap new files
  are refused with "Docist is busy, try again later."; at a visitor's cap
  that visitor is told their staging limit. Size the disk for
  4 GB of staging plus a day of results, or lower the caps; with the
  connector on, add 4 GB for `files/`.
- **`output/` size.** It has no cap beyond the age limit; a busy day's
  results all sit there for 24 hours.
- **Ephemeral disks.** On Railway without a volume, a redeploy empties all
  three; the `/files` janitor then drops the rows of files that are gone.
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

#### Old rows

Usage rows, used or expired email tokens and revoked API keys older than
`DOCIST_DATA_RETENTION_DAYS` (90 by default) are deleted at most once an hour
per worker, on the back of incoming requests, the same way the `output/` and
`staging/` janitors run. Several workers may run it close together; that is
safe, and a failure is logged without affecting the request. User rows are
never touched. To see what it would remove, or to run it by hand:

```bash
flask --app app cleanup-data --dry-run   # count only
flask --app app cleanup-data             # delete, and print the counts
```

#### Deleting an account

A user deletes their own account at the bottom of `/account`, typing their
password again. The operator can do the same from a shell in the service:

```bash
flask --app app delete-user someone@example.com          # asks first
flask --app app delete-user someone@example.com --yes
```

Both revoke a live Polar subscription first and then delete the Polar
customer, asking Polar to anonymise its email and name. If Polar refuses
either, nothing is deleted and the command says why; while billing is off, a
user with any subscription row is refused the same way. `--skip-billing`
deletes without calling Polar at all: use it only after cancelling the
subscription and deleting the customer (external id = the user's id) in the
Polar dashboard yourself. Each deletion is logged as `Deleted account <id>`,
and each refusal as `Account <id> not deleted: <reason>`. A webhook for the
account that arrives later matches no user, and one for a subscription that
still charges revokes it (below).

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

The service runs in Railway's US West region (`sfo`, the service's region
setting). The landing page says "Files are processed on servers in the US",
which is true only while the service runs in a US region: moving it out of
the US means changing that line first.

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

### Billing (Polar)

One paid plan, $4 a month, monthly only, with Polar as merchant of record.
`DOCIST_POLAR_SERVER` picks Polar's sandbox (test cards, no real money) or
production (real payments). **The sandbox runs only on a test copy** with its
own address, never on the public site: there a test card would buy a real
account a paid plan for nothing. The public site gets the production settings
when charging starts.

At Polar, in the environment you are setting up (sandbox.polar.sh or
polar.sh):

1. Create one product: recurring, monthly, $4. Copy its id into
   `DOCIST_POLAR_PRODUCT_ID`. Turn plan changes in the customer portal off
   (there is one plan), and set the payment retry settings so that only the
   end of the retries revokes a subscription: a subscriber keeps paid access
   while Polar retries a failed card.
2. Create an organization access token with these scopes, and set it as
   `DOCIST_POLAR_ACCESS_TOKEN`:
   - `customers:read` and `customers:write`: checkout looks up, or creates,
     the account's own Polar customer, and account deletion deletes it;
   - `checkouts:write`: checkout;
   - `customer_sessions:write`: the Manage billing button;
   - `subscriptions:write`: revoking a subscription, from account deletion
     and from the webhook.
3. Add a webhook endpoint `<DOCIST_BASE_URL>/billing/webhook` with the
   `subscription.*` events. Set its secret as `DOCIST_POLAR_WEBHOOK_SECRET`.
4. Check `DOCIST_BASE_URL` is the address Polar should send people back to.
   Billing stays off without it, and return links are only ever built from
   it.

How it behaves:

- `/pricing` shows a Free card and a Monthly card. With billing off the
  Monthly card lists what paid gives and says "Coming soon", with no price
  and no button. With billing on it shows `DOCIST_PRICE_MONTHLY`, and a
  signed-in, verified free user gets the subscribe button with the refund
  rule under it.
- Checkout first gets the Polar customer whose external id is the user's id,
  or creates it with the account's email, then opens a checkout for that
  customer's id and returns the user to `/account?checkout_id=…`. Polar's
  checkout would otherwise attach the payment to whichever customer has the
  email typed into it, so it is never left to the email. If the lookup or the
  create fails (another Polar customer already has this email, say), the
  user sees "Billing isn't available right now", no checkout is made, and the
  log names the user and the error's type and HTTP status, never Polar's error
  text (which can echo the email). The return only shows a "being confirmed" note; **only
  a signed webhook changes the plan.** A Polar customer is matched to a
  Docist account by that id alone, never by email.
- `/account` shows "renews on", "ends on", "ended on" or "Payment failed:
  update your card", and a **Manage billing** button that opens a fresh
  Polar customer-portal session, where a subscriber cancels or changes the
  card.
- The subscription's state lives in `billing_subscriptions` (one row per
  user), which `db.create_all` creates on start, with
  `billing_webhook_events` (the ids of handled webhooks) and
  `billing_pending_revokes` (see below). `users` is unchanged.
- A Polar failure in checkout or the portal shows "Billing isn't available
  right now" and logs the error; it never answers 500.

**The webhook.** `POST /billing/webhook` answers only when
`DOCIST_POLAR_WEBHOOK_SECRET` is set (404 otherwise), and keeps working while
another setting has switched checkout off, so Polar never sees a run of
failures and turns the endpoint off. It checks the Standard Webhooks
signature (403 if wrong, missing or more than 5 minutes off), handles each
`webhook-id` once (a redelivery gets 200 `duplicate`; the id is stored in the
same transaction as the event's changes, so an event that failed is handled
again on Polar's retry), ignores an event older than the stored state (202
`stale`), and finds the account only by the external customer id.
`DOCIST_POLAR_PRODUCT_ID` scopes it: a subscription event whose product is
any other product sold in the same Polar organization is answered 202
`ignored` and changes nothing (no plan change, no revoke, no pending
revoke), logged at info as `Polar subscription.<event> for subscription <id>
is for product <id>, not Docist's; ignored`. The organization may sell other
things beside Docist. The webhook takes
the same row lock on the user that account deletion takes, so an event that
arrives during a deletion waits for it. The subscription's status decides
the plan: a subscription Polar is still charging or retrying gives
`monthly` (`active` and `trialing`, and `past_due` and `unpaid` while Polar
retries the card, when the account page says the payment failed).
`subscription.revoked` and every other status give `free`: `paused`,
`trial_ended`, `incomplete`, `canceled` and any status Docist doesn't know,
since nothing is being charged. A paused subscription that resumes is paid
again on its next event. Only `free` and `monthly` are ever changed.

**A subscription with no account behind it.** An event for Docist's product
whose external id names no live account (deleted, or none at all) changes nothing and is
logged as a warning: `Polar subscription.<event> for subscription <id>
(status <status>) names no live account (no external id | its external id
matches none)`; the external id itself, a deleted account's user id, is
never logged. If that subscription is still
charging (`active`, `trialing`, `past_due` or `unpaid`; for example a
checkout that finished after its account was deleted), the webhook revokes
it at Polar at once; a `paused` or `trial_ended` one charges nothing and is
left alone. If the revoke fails, the webhook still answers 202
(Polar turns an endpoint off after 10 failed deliveries in a row), keeps the
subscription's id in `billing_pending_revokes`, and logs `Polar subscription
<id> still charges with no account behind it; its revoke is retried hourly`.
Once an hour, on the back of a request, each pending revoke is tried again;
the row is deleted when Polar confirms the revoke (or sends an event showing
the subscription ended), and each failure logs `Polar revoke of subscription
<id> failed: <error type> (HTTP <status>)`. **What to look for:** after 24 hours of failures for one
subscription, an error a day says `Polar subscription <id> has not been
revoked for <n> hours and may still be charging with no account behind it`.
When you see it, revoke that subscription in the Polar dashboard; the next
retry then finds it already canceled and removes the row. A run of these for
every subscription usually means the token is for the wrong organization or
environment, or billing is off.

**When a revoke counts as done.** Revoking a subscription
(`utils/billing.revoke_subscription`, `DELETE /v1/subscriptions/{id}`)
succeeds on exactly two answers from Polar: success, and 403
`AlreadyCanceledSubscription`. Everything else is a failure: billing off, 404
(which a token for the wrong organization also gets, while the real
subscription keeps charging), 409 `SubscriptionLocked`, 422, 429, a 5xx, a
network error or a timeout. Every failed revoke is logged at error level as
`Polar revoke of subscription <id> failed: <error type> (HTTP <status>)`; the
status is there only for an answer from Polar, and Polar's error text is
never logged. Search the log for that line to
find a subscription that may still be charging, and revoke it in the Polar
dashboard. The webhook and the hourly retry count a revoke as done on the
same two answers.

Deleting the Polar customer (`utils/billing.delete_customer`,
`DELETE /v1/customers/external/{user id}`) succeeds on success and on 404 (no
customer with that id: the person never reached checkout, or it is already
deleted). Every other answer is logged at error level as `Polar delete of a
deleted account's customer failed: <error type> (HTTP <status>)` and raised.
The line names no account; account deletion then logs `Account <id> not
deleted: Polar did not delete the customer ...` and keeps the account, so a
retry finishes it. To find a customer left behind some other way, look in
Polar's customers for an external id that names no Docist account.

## What the hardening gives you

- **Accounts** — email and password (scrypt hashes via Werkzeug), signed
  session cookie (`HttpOnly`, `SameSite=Lax`, `Secure` with
  `DOCIST_COOKIE_SECURE=1`), 30-day sessions. Changing or resetting the
  password, or "sign out everywhere", ends every other session. A password
  reset also revokes every API key. Login, signup, forgot-password and
  resend-verification are throttled per IP (and per email for login and
  forgot).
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
- No admin UI or OAuth. Billing is Polar's (above); a plan can also be set
  with `flask set-plan`.
