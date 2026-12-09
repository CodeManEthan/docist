# What personal data Docist keeps

This is an inventory of every piece of personal data Docist stores or logs,
where it lives and how long it lasts, read from the code. File and line
references point at the code as of this document's commit. The `/privacy`
page is the visitor-facing summary of this file; its retention figures are
read from the running app's config, so they follow the env vars below.

"Operator" below means whoever runs the Docist instance.

## Summary

| Data | Where | How long | Controlled by |
|---|---|---|---|
| Email address, password hash, account dates, plan | database, `users` table | until the user deletes the account (Account page) or the operator runs `flask delete-user` | none |
| Session cookie (user id, session epoch, CSRF token, anonymous owner id) | the visitor's browser, signed | 30 days after sign-in; browser session when signed out | none (fixed at 30 days in `app.py`) |
| API key hash, prefix, label, dates | database, `api_keys` table | active keys: until the account is deleted; revoked keys: `DOCIST_DATA_RETENTION_DAYS` after revoking (default 90), or sooner if the account is deleted | `DOCIST_DATA_RETENTION_DAYS` (revoked keys only) |
| Email verify / reset token hashes | database, `email_tokens` table | usable 48 h / 1 h; deleted `DOCIST_DATA_RETENTION_DAYS` after use or expiry (default 90), or when the account is deleted | lifetimes fixed in `models.py`; deletion by `DOCIST_DATA_RETENTION_DAYS` |
| Daily usage counts per user | database, `usage` table | `DOCIST_DATA_RETENTION_DAYS` after the day (default 90), or when the account is deleted | `DOCIST_DATA_RETENTION_DAYS` |
| Daily usage counts per hashed IP | database, `usage` table | `DOCIST_DATA_RETENTION_DAYS` after the day (default 90) | `DOCIST_DATA_RETENTION_DAYS` |
| Subscription id and status, per user | database, `billing_subscriptions` table | until the account is deleted | none |
| Processed webhook ids | database, `billing_webhook_events` table | the rows are never deleted (no personal data) | none |
| Email, payment details, subscription history | Polar, the payment provider | Polar's own retention | outside Docist |
| Raw client IPs and emails in throttles | worker memory | at least the throttle window; until restart at worst | `DOCIST_RATE_WINDOW` (POST limiter only) |
| Uploaded files | per-request temp directory | until the request ends | none |
| Results (with the uploaded file's name in the file name) | `output/` | `DOCIST_OUTPUT_MAX_AGE_MINUTES` (default 1440 = 24 h), then pruned | `DOCIST_OUTPUT_MAX_AGE_MINUTES` |
| Packet Builder staged PDFs, thumbnails, original file names | `staging/` | `DOCIST_STAGING_TTL_MINUTES` after last use (default 120) or `DOCIST_STAGING_MAX_HOURS` after adding (default 24) | those two env vars |
| Packet drafts, paper choice, walkthrough state | the visitor's browser (`localStorage`) | drafts: `DOCIST_STAGING_MAX_HOURS`, at most 10; the rest until cleared | `DOCIST_STAGING_MAX_HOURS` (drafts) |
| Email address and email body (with a live link) | server log (console backend) or the mail provider (SMTP, Resend) | whatever the log or provider keeps | outside Docist |
| Upload file names, request paths, user ids in error logs | server log | whatever the log host keeps | outside Docist |

## Accounts

**Email address.** `users.email`, normalized to lower case
(`models.py:72`, normalized by `models.py:81-82` and `routes/auth.py:89-90`).
Written at sign-up (`routes/auth.py:258-262`).

**Password hash.** `users.password_hash` (`models.py:73`), made by
Werkzeug's `generate_password_hash` (`models.py:84-85`; scrypt with a random
salt by default). The plain password is never stored or logged.

**Account metadata.** `verified_at`, `plan`, `session_epoch`, `disabled` and
`created_at` (`models.py:74-78`).

**Retention.** Until the account is deleted: by the user from the Account
page (`routes/account.py:141`), or by the operator with
`flask delete-user EMAIL` (`app.py:546-585`). Both run the same code
(`utils/account_deletion.py`); see [Deleting an account](#deleting-an-account).
The cleanup of old rows (see [Deleting old rows](#deleting-old-rows)) never
deletes a `users` row. No env var controls how long a user row is kept.

## Sessions

**What.** Flask's signed cookie session. Signing in stores `uid` and `epoch`
(`utils/identity.py:105-111`). Any visitor may also get a `csrf` token
(`utils/csrf.py:30`) and an `owner` id, 16 random bytes that tie a guest's
results to their browser (`utils/identity.py:121-129`). The cookie is signed
with `SECRET_KEY`, not encrypted: its contents are readable by the browser
that holds it, and nothing about the session is stored on the server.

**Where.** The visitor's browser only.

**How long.** A sign-in makes the session permanent
(`utils/identity.py:110`), and `PERMANENT_SESSION_LIFETIME` is 30 days
(`app.py:261`). A guest session (CSRF token, owner id) lasts until the
browser closes. Changing the password, "sign out everywhere" and a password
reset bump `session_epoch`, which invalidates every earlier session
(`models.py:90-92`, `routes/account.py:69-97`). A new account starts at a
random epoch (`models.py:59-62`), so a cookie left from a deleted account
can't match a later account that is given the same id. Deleting the account
removes the row the session check reads, which ends every session at once.
The 30 days are fixed in code; no env var.

**Secret key.** `DOCIST_SECRET_KEY`, or a key persisted in
`instance/secret_key` (`app.py:247-254`). Not personal data, but it keys the
IP hashes, owner tags and session signatures below; rotating it signs everyone
out and unlinks every stored IP hash from the address it came from.

## API keys

**What.** `api_keys` rows: the sha256 of the key (`key_hash`), its first 12
characters (`prefix`, shown on `/account`), the user's label, and
`created_at`, `last_used_at`, `revoked_at` (`models.py:103-113`,
written by `models.py:118-130`). The raw key appears once, in the response to
the request that created it (`routes/account.py:112-116`), and is never stored.
`last_used_at` is updated on every authenticated API call
(`models.py:145-147`).

**How long.** Revoking a key sets `revoked_at` (`routes/account.py:121-130`,
`models.py:150-157`); the row is deleted `DOCIST_DATA_RETENTION_DAYS` (default 90) after that time
(see "Deleting old rows" below). An active key's row is kept, however old,
until the account is deleted, which deletes every key row.

## Email verification and reset tokens

**What.** `email_tokens` rows: the token's sha256, purpose, expiry, use time
and creation time (`models.py:200-209`, written by `models.py:214-232`). The
raw token only travels in the emailed link.

**How long.** A verify token works for 48 hours, a reset token for 1 hour
(`models.py:26-29`); a new reset token voids older unused ones
(`models.py:220-226`, which marks them used). A used row is deleted
`DOCIST_DATA_RETENTION_DAYS` (default 90) after `used_at`, an unused one that
long after `expires_at` (see "Deleting old rows" below); a live token is
kept until the account is deleted. The lifetimes are constants in code; no env var.

## Metering by IP: daily usage

**What.** One `usage` row per subject per UTC day with a count of successful
operations (`models.py:160-166`, written by `utils/metering.py:124-140`).
For a guest or an unverified account the subject is `ip:` plus the first 16
hex characters of an HMAC-SHA256 of the client IP, keyed by `SECRET_KEY`
(`utils/identity.py:40-49`); the raw IP is never written to the database. An
IPv6 client is grouped by its /64 network (`utils/identity.py:26-37`). For a
verified account the subject is `u:<user id>` (`utils/metering.py:60`).

**How long.** A row is deleted once its `day` is more than
`DOCIST_DATA_RETENTION_DAYS` (default 90) before today, UTC (see "Deleting
old rows" below). Deleting an account also deletes its `u:<user id>` rows at
once; `ip:` rows hold no user id, so they are left to this cleanup. Only today's row is ever read, by the daily limit and the
usage line on `/account` and in the nav (`utils/metering.py`), so deleting
older rows changes no limit or page. (The daily limits themselves are `DOCIST_LIMIT_ANON`,
`DOCIST_LIMIT_FREE` and `DOCIST_LIMIT_PAID`, `app.py:271-273`.)

## Deleting old rows

`utils/retention.py` deletes, in one transaction: `usage` rows older than
the limit, `email_tokens` rows used or expired more than the limit ago, and
`api_keys` rows revoked more than the limit ago. It never deletes `users`
rows, active keys, live tokens or `billing_subscriptions` rows; those go
only when the account is deleted. The cleanup and account deletion are
both conditional DELETEs, so whichever runs first removes a row and the
other finds nothing to do, and they delete the three tables in the same
order (`DELETE_ORDER` in `utils/retention.py`), so they can't deadlock. The limit is `DOCIST_DATA_RETENTION_DAYS`
(default 90; `0` turns it off, and the three tables then keep their rows
forever). It runs at most once an hour per worker on the next request
(`RetentionJanitor` in `utils/cleanup.py`, called beside the output and
staging janitors in `app.py`), so on a quiet server a row can outlive the
limit until the next request after it. `flask --app app cleanup-data`
runs it by hand and prints the counts; `--dry-run` only counts.

## Raw IPs and email addresses in memory (throttles)

**What.** The per-IP POST rate limiter keys on the raw client IP
(`app.py:403-405`, `utils/ratelimit.py:17`). The sign-in, sign-up, resend and
forgot-password throttles key on the raw IP and, for sign-in and
forgot-password, on the normalized email address (`routes/auth.py:51-58`,
used at `routes/auth.py:246`, `293`, `356`, `372`).

**Where.** Each worker process's memory. Never written to disk or the
database.

**How long.** A key's timestamps are dropped once they leave the window
(`utils/ratelimit.py:19-23`): `DOCIST_RATE_WINDOW` seconds for the POST
limiter (default 60, `app.py:263`), 15 minutes or 1 hour for the auth
throttles (fixed in `routes/auth.py:53-58`). But a key whose window has
passed is only removed from the dictionary once the limiter holds more than
1024 keys (`utils/ratelimit.py:34-39`), so on a quiet instance an IP or email
can stay in memory until the worker restarts.

## Uploads

**What.** Every file sent to a tool or to `/api/v1`.

**Where.** A `tempfile.TemporaryDirectory` per request, in the system temp
directory (for example `routes/merge.py:74`, `routes/convert.py:148`,
`routes/pages.py:145`, `routes/api.py:231`). Work on them runs in a forked
child process (`pdf_ops/jobs.py`). The Word engine copies a file into its own
temp directory for the length of one LibreOffice call
(`pdf_ops/office.py:601`).

**How long.** Until the request ends: the directory is removed when the
`with` block exits. A worker killed mid-request can leave its directory behind
in the system temp directory; Docist does not sweep that. No env var.

`uploads/` (`app.py:239`, `242`) is created at start but no current route
writes to it.

## Results: `output/`

**What.** The finished file of every browser tool. Its stored name is a
16-hex owner tag (an HMAC of the user id or of the guest session's owner id),
32 random hex characters, then a name derived from the upload's file name, for
example `…_report-merged.pdf` (`utils/naming.py:22-34`, used e.g. at
`routes/merge.py:114`). Only the owner's session can download it
(`routes/merge.py:134-150`). API calls write nothing here: the file streams
back from the request's temp directory (`routes/api.py:1-13`).

**Where.** `OUTPUT_FOLDER` = `output/` (`app.py:240`).

**How long.** Files older than `DOCIST_OUTPUT_MAX_AGE_MINUTES` (default 1440,
i.e. 24 hours; `app.py:265`) are deleted by the output janitor
(`utils/cleanup.py:10-34`, `app.py:396`). The janitor runs at most every 5
minutes and only when a request arrives (`app.py:427-430`), so a file can
outlive the limit until the next request after it.

## Packet Builder staging: `staging/`

**What.** For each file added in the Packet Builder: the converted PDF
(`doc.pdf`), cached page thumbnails, and `meta.json` holding the owner tag,
the metering subject (hashed IP or user id), a key made from the sha256 of
the upload, the original file name, type, page count, size, creation time and
the browser tabs holding it (`utils/staging.py:405-436`; the name and hash
come from `routes/packet_stage.py:184-187`). The upload itself is not kept,
only the PDF made from it. `.ledger.json` repeats the owner, key, type and
size per subject (`utils/staging.py:670-674`). Lane files are named by a hash
of the subject (`utils/staging.py:203-204`, `631`).

**Where.** `STAGING_FOLDER` = `staging/` (`app.py:241`).

**How long.** An entry is dead `DOCIST_STAGING_TTL_MINUTES` after a tab last
renewed it (default 120) or `DOCIST_STAGING_MAX_HOURS` after it was added
(default 24), whichever comes first (`app.py:266-267`,
`utils/staging.py:267-277`). The staging janitor deletes dead entries at most
every 5 minutes, on the next request (`app.py:397`, `429`;
`utils/staging.py:572-595`). Lane files untouched for a day and temp
directories older than an hour are removed by the same sweep
(`utils/staging.py:79-80`).

## Billing (Polar, sandbox)

**What.** `billing_subscriptions`, one row per user who has been through
checkout: the Polar subscription id, its status, period end, cancel flag, end
date and the time of the newest applied webhook (`models.py:271-289`).
`billing_webhook_events` holds each processed Polar `webhook-id` with its
event type and arrival time (`models.py:292-298`): no user id, email or
amount.

**Sent to Polar.** Checkout and the customer portal send the user's id as
`external_customer_id` (`utils/billing.py:96-114`). Polar collects the email
address and payment details itself, on its own checkout page, and keeps them
as merchant of record under its own terms.

**How long.** The subscription row lasts until the account is deleted.
Webhook ids are never deleted; they are needed to recognize a redelivery.

## The visitor's browser: `localStorage`

Not stored by the server, but written by Docist's pages:

- Packet Builder drafts under `packet-draft:<tab>`: the packet's layout, file
  names, stage ids, sizes and hashes (`static/packet-model.js:1337-1358`,
  `1419-1426`). Pruned on load to the 10 newest and to
  `DOCIST_STAGING_MAX_HOURS` (`static/packet-model.js:1455-1468`,
  `static/packet.js:2665`).
- The chosen paper size, `docist.paper` (`static/paper.js`).
- Walkthrough progress, `docist.walkthrough.*` (`static/walkthrough.js:12`).

## Email sends

**What.** Sign-up and "resend" send a verify email; "forgot password" sends a
reset email. Each carries the recipient's address and a link with a live,
single-use token (`routes/auth.py:181-216`).

Deleting an account sends one last email to the address, saying the account
and its data were deleted (`utils/account_deletion.py:139-162`).

**Where it goes**, by `DOCIST_EMAIL_BACKEND` (`utils/mailer.py:41-42`):

- `console` (the default): the recipient, subject and full body, link
  included, are written to the server log at WARNING
  (`utils/mailer.py:70-72`). Anyone who can read the log can use the link
  until it expires or is used.
- `smtp`: handed to the SMTP server in `DOCIST_SMTP_HOST`
  (`utils/mailer.py:75-105`).
- `resend`: sent to Resend's API, `https://api.resend.com/emails`
  (`utils/mailer.py:33`, `108-132`). Resend then holds the address and the
  message under its own retention.

**Also logged.** A failed send logs the recipient address
(`utils/mailer.py:160`).

**How long.** Outside Docist: the log host's retention for `console`, the
mail server's or Resend's for the others.

## Other logs

Docist logs to stderr; it keeps no log files itself. gunicorn runs without an
access log (`Dockerfile:51`, `run.sh:37`), so request lines and IPs are not
logged by Docist. A host such as Railway or systemd's journal may keep stderr
and its own request logs under its own retention.

What can reach the log:

- An unexpected error: method and path (`routes/errors.py:37-42`). Paths
  under `/verify/` and `/reset/` carry a token.
- A failed Packet Builder conversion: the upload's file name
  (`utils/staging.py:836-837`).
- A failed usage count: the metering subject, i.e. `u:<user id>` or a hashed
  IP (`utils/metering.py:138`).
- Console-backend emails, above.

## What Docist does not do

No analytics, tracking pixels, third-party scripts or ad networks. Fonts and
scripts are served from `static/` (`templates/_fonts.html`), so a visitor's
browser contacts no other host when a page loads. The only outbound calls the server
makes with personal data are the email sends above and, with billing on, the
user id sent to Polar.

## Deleting an account

A signed-in user deletes their account at the bottom of `/account`, by typing
their password again (`routes/account.py:141-170`); wrong passwords count
against the sign-in throttles. The operator runs the same code with
`flask delete-user EMAIL` (`app.py:546-585`). The code is
`utils/account_deletion.py`:

1. **Subscription first.** If the user's `billing_subscriptions` row is not
   ended (`utils/billing.py:323`), the subscription is revoked at Polar
   immediately (`utils/billing.py:117-135`). If billing is off, the row has no
   Polar id, or Polar can't be reached or refuses, nothing is deleted
   (`utils/account_deletion.py:57-76`). The operator command can override
   this with `--skip-billing`.
2. **One transaction** deletes the rows (`utils/account_deletion.py:79-104`).
3. **Files** are removed after the commit, best effort
   (`utils/account_deletion.py:107-120`).
4. The user is signed out, sent to the home page, and sent the email above.

Item by item, against this document:

| Item | On deletion |
|---|---|
| `users` row: email, password hash, dates, plan, epoch | deleted |
| Session cookies | stop working: the session check finds no user for the `uid`, and a later account with the same id starts at a different epoch. The cookie in the deleting browser is cleared of `uid`/`epoch`; its CSRF token and guest owner id stay, as for any signed-out visitor. |
| `api_keys` rows | deleted, so every key is refused at once |
| `email_tokens` rows | deleted |
| `usage` rows `u:<user id>` | deleted |
| `usage` rows `ip:<hash>` | **stay** until the cleanup deletes them, `DOCIST_DATA_RETENTION_DAYS` after their day. They carry no user id and can't be tied to the account; they are shared with anyone on the same IP. |
| `billing_subscriptions` row | deleted, after the subscription is revoked at Polar |
| `billing_webhook_events` rows | **stay.** Webhook ids only, no user. A later webhook for the deleted user (Polar sends `subscription.revoked`) finds no user, is answered 202 `ignored` and creates nothing (`utils/billing.py:231-238`, `284`). |
| Results in `output/` with the user's owner tag | deleted (`utils/cleanup.py:37-54`) |
| Packet Builder entries in `staging/` with the user's owner tag | deleted, live or not (`utils/staging.py:563-589`) |
| Results and staged files made while signed out | **stay** until they expire as above: they belong to the browser's guest owner id, not to the account. |
| Uploads | nothing to delete: gone when each request ends |
| Raw IPs and emails in throttle memory | **stay** until their window passes or the worker restarts; they are per worker and in memory only. |
| Browser `localStorage` (drafts, paper size, walkthrough) | **stay.** The server can't reach them; `/privacy` tells the user to clear the site's data. Drafts point at staged files that are now deleted. |
| Emails already sent, server logs | **stay**, under the mail provider's and log host's retention. The deletion logs the user id (not the email) and whether a subscription was revoked. |
| Polar's customer record and payment history | **stay** at Polar, under its terms and tax obligations. Docist only revokes the subscription. |

The same address can sign up again afterwards, as a new account with a new
id (`models.py:69`: SQLite databases created from now on never reuse an id;
Postgres never does).
