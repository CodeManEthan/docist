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
| Email address, password hash, account dates, plan | database, `users` table | until the account is deleted, by its user (Account page) or the operator (`flask delete-user`) | none |
| Session cookie (user id, session epoch, CSRF token, anonymous owner id) | the visitor's browser, signed | 30 days after sign-in; browser session when signed out | none (fixed at 30 days in `app.py`) |
| API key hash, prefix, label, dates | database, `api_keys` table | active keys: until the account is deleted; revoked keys: `DOCIST_DATA_RETENTION_DAYS` after revoking (default 90) | `DOCIST_DATA_RETENTION_DAYS` (revoked keys only) |
| Email verify / reset token hashes | database, `email_tokens` table | usable 48 h / 1 h; deleted `DOCIST_DATA_RETENTION_DAYS` after use or expiry (default 90) | lifetimes fixed in `models.py`; deletion by `DOCIST_DATA_RETENTION_DAYS` |
| Subscription id, status, period end, end date, last event time | database, `billing_subscriptions` table | until the account is deleted | none |
| Handled webhook ids and event types (no personal data) | database, `billing_webhook_events` table | until the operator deletes the row | none |
| Polar subscription ids still to be revoked, with retry counts (no user id, no email) | database, `billing_pending_revokes` table | until Polar confirms the revoke, then deleted | none |
| Account id (as Polar's external customer id) and email address; what you type at checkout | Polar, the merchant of record | the customer: until the account is deleted, when Docist deletes it at Polar and asks Polar to anonymise its email and name; orders and payments: Polar's own retention | outside Docist |
| Connected apps (only with `DOCIST_MCP_REMOTE` on): per Allow, the account, the app, its redirect URI, scope, resource, when connected and last used | database, `oauth_grants` table | until disconnected, unused for 30 days, or the account is deleted | lifetimes fixed in `models.py` |
| Sign-in code and token hashes of connected apps, with their expiry and use times | database, `oauth_codes` and `oauth_tokens` tables | codes usable 5 min, access tokens 1 h, refresh tokens 30 days; deleted a day after expiry, at once on disconnect | fixed in `models.py` |
| App registrations: the app's declared name, redirect URIs, secret hash, dates (nothing about a person) | database, `oauth_clients` table | unapproved: 24 h; approved: until `DOCIST_DATA_RETENTION_DAYS` after its last grant ended | `DOCIST_DATA_RETENTION_DAYS` (approved apps) |
| Files for an assistant (only with `DOCIST_MCP_REMOTE` on): uploads on `/files` and the results tools make, with their names, sizes, kind and times | `files/`, named by id, and the database, `connector_files` table | `DOCIST_OUTPUT_MAX_AGE_MINUTES` after arriving, as set when it arrived (default 1440 = 24 h), or until deleted on `/files` or with the account | `DOCIST_OUTPUT_MAX_AGE_MINUTES` |
| Daily usage counts per hashed IP or per user | database, `usage` table | `DOCIST_DATA_RETENTION_DAYS` after the day (default 90) | `DOCIST_DATA_RETENTION_DAYS` |
| Raw client IPs and emails in throttles | worker memory | at least the throttle window; until restart at worst | `DOCIST_RATE_WINDOW` (POST limiter only) |
| Uploaded files | per-request temp directory | until the request ends | none |
| Results (with the uploaded file's name in the file name) | `output/` | `DOCIST_OUTPUT_MAX_AGE_MINUTES` (default 1440 = 24 h), then pruned | `DOCIST_OUTPUT_MAX_AGE_MINUTES` |
| Packet Builder staged PDFs, thumbnails, original file names | `staging/` | `DOCIST_STAGING_TTL_MINUTES` after last use (default 120) or `DOCIST_STAGING_MAX_HOURS` after adding (default 24) | those two env vars |
| Packet drafts, paper choice, walkthrough off switch; walkthrough place | the visitor's browser (`localStorage`; the walkthrough's place in `sessionStorage`) | drafts: `DOCIST_STAGING_MAX_HOURS`, at most 10; the walkthrough's place until the tab closes; the rest until cleared | `DOCIST_STAGING_MAX_HOURS` (drafts) |
| Email address and email body (with a live link) | server log (console backend) or the mail provider (SMTP, Resend) | whatever the log or provider keeps | outside Docist |
| Upload file names, request paths, user ids in error logs | server log | whatever the log host keeps | outside Docist |

## Accounts

**Email address.** `users.email`, normalized to lower case
(`models.py:63`, normalized by `models.py:72-73` and `routes/auth.py:89-90`).
Written at sign-up (`routes/auth.py:258-262`).

**Password hash.** `users.password_hash` (`models.py:64`), made by
Werkzeug's `generate_password_hash` (`models.py:75-76`; scrypt with a random
salt by default). The plain password is never stored or logged.

**Account metadata.** `verified_at`, `plan`, `session_epoch`, `disabled` and
`created_at` (`models.py:65-69`).

**Retention.** A user row, its active keys, live tokens and subscription row
stay until the account is deleted (see
[Deleting an account](#deleting-an-account)); its old usage rows, spent tokens
and revoked keys go earlier (see [Deleting old rows](#deleting-old-rows)).
`DOCIST_DATA_RETENTION_DAYS` controls how long usage rows, used or expired
tokens and revoked keys are kept; no env var controls the rest.

**Ids.** `users` is created with SQLite's `AUTOINCREMENT` (Postgres sequences
never reuse ids either), so a deleted account's id is never handed to a later
sign-up on a database created since. A new account's `session_epoch` starts
at a random number, so a cookie left from a deleted account cannot match a
later account that gets the same id on an older SQLite database.

## Sessions

**What.** Flask's signed cookie session. Signing in stores `uid` and `epoch`
(`utils/identity.py:105-111`). Any visitor may also get a `csrf` token
(`utils/csrf.py:28`) and an `owner` id, 16 random bytes that tie a guest's
results to their browser (`utils/identity.py:121-129`). The cookie is signed
with `SECRET_KEY`, not encrypted: its contents are readable by the browser
that holds it, and nothing about the session is stored on the server.

**Where.** The visitor's browser only.

**How long.** A sign-in makes the session permanent
(`utils/identity.py:110`), and `PERMANENT_SESSION_LIFETIME` is 30 days
(`app.py:243`). A guest session (CSRF token, owner id) lasts until the
browser closes. Changing the password, "sign out everywhere" and a password
reset bump `session_epoch`, which invalidates every earlier session
(`models.py:81-83`, `routes/account.py:59-87`). The 30 days are fixed in
code; no env var.

**Secret key.** `DOCIST_SECRET_KEY`, or a key persisted in
`instance/secret_key` (`app.py:229-236`). Not personal data, but it keys the
IP hashes, owner tags and session signatures below; rotating it signs everyone
out and unlinks every stored IP hash from the address it came from.

## API keys

**What.** `api_keys` rows: the sha256 of the key (`key_hash`), its first 12
characters (`prefix`, shown on `/account`), the user's label, and
`created_at`, `last_used_at`, `revoked_at` (`models.py:94-104`,
written by `models.py:109-121`). The raw key appears once, in the response to
the request that created it (`routes/account.py:102-106`), and is never stored.
`last_used_at` is updated on every authenticated API call
(`models.py:136-138`).

**How long.** Revoking a key sets `revoked_at` (`routes/account.py:111-120`,
`models.py:141-148`); the row is deleted `DOCIST_DATA_RETENTION_DAYS`
(default 90) after that time (see [Deleting old rows](#deleting-old-rows)).
An active key's row is kept, however old.

## Email verification and reset tokens

**What.** `email_tokens` rows: the token's sha256, purpose, expiry, use time
and creation time (`models.py:191-200`, written by `models.py:205-223`). The
raw token only travels in the emailed link.

**How long.** A verify token works for 48 hours, a reset token for 1 hour
(`models.py:26-29`); a new reset token voids older unused ones
(`models.py:211-217`, which marks them used). A used row is deleted
`DOCIST_DATA_RETENTION_DAYS` (default 90) after `used_at`, an unused one that
long after `expires_at` (see [Deleting old rows](#deleting-old-rows)); a live
token is never deleted. The lifetimes are constants in code; no env var.

## Metering by IP: daily usage

**What.** One `usage` row per subject per UTC day with a count of successful
operations (`models.py:151-157`, written by `utils/metering.py:130-153`; a
connector tool call whose result could not be saved takes its operation back,
`utils/metering.py:156-166`).
For a guest or an unverified account the subject is `ip:` plus the first 16
hex characters of an HMAC-SHA256 of the client IP, keyed by `SECRET_KEY`
(`utils/identity.py:40-49`); the raw IP is never written to the database. An
IPv6 client is grouped by its /64 network (`utils/identity.py:26-37`). For a
verified account the subject is `u:<user id>` (`utils/metering.py:66`).

**How long.** A row is deleted once its `day` is more than
`DOCIST_DATA_RETENTION_DAYS` (default 90) before today, UTC (see
[Deleting old rows](#deleting-old-rows)). Only today's row is ever read, by
the daily limit and the usage line on `/account` and in the nav
(`utils/metering.py`), so deleting older rows changes no limit or page. (The
daily limits themselves are `DOCIST_LIMIT_ANON`,
`DOCIST_LIMIT_FREE` and `DOCIST_LIMIT_PAID`, `app.py:252-254`.)

## Deleting old rows

`utils/retention.py` deletes, in one transaction: `usage` rows older than the
limit, `email_tokens` rows used or expired more than the limit ago, and
`api_keys` rows revoked more than the limit ago. It never deletes `users`
rows, active keys or live tokens. The limit is `DOCIST_DATA_RETENTION_DAYS`
(default 90; `0` turns the cleanup off, and the three tables then keep their
rows forever). It runs at most once an hour per worker on the next request
(`RetentionJanitor` in `utils/cleanup.py`, called beside the output and
staging janitors at `app.py:406`), so on a quiet server a row can outlive the
limit until the next request after it. The deletes run in a fixed table
order, `DELETE_ORDER` in `utils/retention.py`, and any other code that
deletes from these tables in one transaction uses the same order, so the two
can't deadlock. `flask --app app cleanup-data` runs it by hand and prints the
counts; `--dry-run` only counts. `/privacy` states the limit from the running
config, or says the cleanup is off.

## Raw IPs and email addresses in memory (throttles)

**What.** The per-IP POST rate limiter keys on the raw client IP
(`app.py:379-381`, `utils/ratelimit.py:17`). The sign-in, sign-up, resend and
forgot-password throttles key on the raw IP and, for sign-in and
forgot-password, on the normalized email address (`routes/auth.py:51-58`,
used at `routes/auth.py:246`, `293`, `356`, `372`).

**Where.** Each worker process's memory. Never written to disk or the
database.

**How long.** A key's timestamps are dropped once they leave the window
(`utils/ratelimit.py:19-23`): `DOCIST_RATE_WINDOW` seconds for the POST
limiter (default 60, `app.py:245`), 15 minutes or 1 hour for the auth
throttles (fixed in `routes/auth.py:53-58`). But a key whose window has
passed is only removed from the dictionary once the limiter holds more than
1024 keys (`utils/ratelimit.py:34-39`), so on a quiet instance an IP or email
can stay in memory until the worker restarts.

## Uploads

**What.** Every file sent to a tool or to `/api/v1`.

**Where.** A `tempfile.TemporaryDirectory` per request, in the system temp
directory (for example `routes/merge.py:74`, `routes/convert.py:148`,
`routes/pages.py:145`, `routes/api.py:233`). Work on them runs in a forked
child process (`pdf_ops/jobs.py`). The Word engine copies a file into its own
temp directory for the length of one LibreOffice call
(`pdf_ops/office.py:601`).

**How long.** Until the request ends: the directory is removed when the
`with` block exits. A worker killed mid-request can leave its directory behind
in the system temp directory; Docist does not sweep that. No env var.

`uploads/` (`app.py:221`, `224`) is created at start but no current route
writes to it.

## Results: `output/`

**What.** The finished file of every browser tool. Its stored name is a
16-hex owner tag (an HMAC of the user id or of the guest session's owner id),
32 random hex characters, then a name derived from the upload's file name, for
example `…_report-merged.pdf` (`utils/naming.py:22-34`, used e.g. at
`routes/merge.py:114`). Only the owner's session can download it
(`routes/merge.py:134-150`). API calls write nothing here: the file streams
back from the request's temp directory (`routes/api.py:1-13`).

**Where.** `OUTPUT_FOLDER` = `output/` (`app.py:222`).

**How long.** Files older than `DOCIST_OUTPUT_MAX_AGE_MINUTES` (default 1440,
i.e. 24 hours; `app.py:247`) are deleted by the output janitor
(`utils/cleanup.py:10-34`, `app.py:372`). The janitor runs at most every 5
minutes and only when a request arrives (`app.py:403-405`), so a file can
outlive the limit until the next request after it.

## Packet Builder staging: `staging/`

**What.** For each file added in the Packet Builder: the converted PDF
(`doc.pdf`), cached page thumbnails, and `meta.json` holding the owner tag,
the metering subject (hashed IP or user id), a key made from the sha256 of
the upload, the original file name, type, page count, size, creation time and
the browser tabs holding it (`utils/staging.py:405-436`; the name and hash
come from `routes/packet_stage.py:185-188`). The upload itself is not kept,
only the PDF made from it. `.ledger.json` repeats the owner, key, type and
size per subject (`utils/staging.py:642-646`). Lane files are named by a hash
of the subject (`utils/staging.py:203-204`, `603`).

**Where.** `STAGING_FOLDER` = `staging/` (`app.py:223`).

**How long.** An entry is dead `DOCIST_STAGING_TTL_MINUTES` after a tab last
renewed it (default 120) or `DOCIST_STAGING_MAX_HOURS` after it was added
(default 24), whichever comes first (`app.py:248-249`,
`utils/staging.py:267-277`). The staging janitor deletes dead entries at most
every 5 minutes, on the next request (`app.py:373`, `405`;
`utils/staging.py:572-595`). Lane files untouched for a day and temp
directories older than an hour are removed by the same sweep
(`utils/staging.py:79-80`).

## The visitor's browser: `localStorage` and `sessionStorage`

Not stored by the server, but written by Docist's pages:

- Packet Builder drafts under `packet-draft:<tab>`: the packet's layout, file
  names, stage ids, sizes and hashes, and `folded`, the ids of the sections
  folded in the grid or collapsed in the list, kept beside the packet and
  never sent to the server (`static/packet-model.js:1337-1367`,
  `1431-1438`). Because the folds are in the draft, a section collapsed in
  the list or folded in the grid stays so after a reload or a restore; a
  draft without the key restores with every section open. Pruned on load to
  the 10 newest and to `DOCIST_STAGING_MAX_HOURS`
  (`static/packet-model.js:1467-1481`, `static/packet.js:3661`).
- The chosen paper size, `docist.paper` (`static/paper.js`).
- The Packet Builder's view, `docist.packet.view` (`list` or `grid`), and
  its grid tile size in pixels, `docist.packet.tile` (`static/packet.js:380-382`).
- Whether the visitor chose "Don't show again" for the walkthrough,
  `docist.walkthrough.dismissed` (`static/walkthrough.js:12`).
- In `sessionStorage`, gone when the tab closes: the walkthrough's current
  step and whether it was ended, `docist.walkthrough.step` and
  `docist.walkthrough.ended` (`static/walkthrough.js:13-14`).

## Billing

**The subscription row.** `billing_subscriptions`, one row per user who has
reached Polar's checkout (`models.py`, `BillingSubscription`): Polar's
subscription id, its status, the current period's end, whether it ends at
that period's end, when it ends or ended, and the time of the newest event
applied. It holds no card details, address or email. No env var controls how
long a row is kept; it stays until the account is deleted.

**Handled webhooks.** `billing_webhook_events` (`models.py`,
`ProcessedWebhook`): the `webhook-id` of each Polar event handled, its event
type and when it arrived, so a redelivery is not applied twice. No user id,
email or other personal data. Kept until the operator deletes the rows.

**Pending revokes.** `billing_pending_revokes` (`models.py`,
`BillingPendingRevoke`): the Polar subscription id of a subscription still
charging after its account is gone, whose revoke at Polar failed, with the
retry count, the last failure's kind (an exception class name) and times. No
user id, email or other personal data. The hourly retry
(`utils/billing.py`, `retry_pending_revokes`) deletes the row once Polar
confirms the revoke.

**What Polar receives from Docist.** Checkout gets or creates the account's
Polar customer, sending the account's id as the external customer id and the
account's email address (`utils/billing.py`, `_account_customer_id`); the
checkout and the customer portal then name that customer (`create_checkout_url`,
`create_portal_url`). The name, card and billing address a subscriber types
at checkout go to Polar directly and never pass through Docist. Polar, as
merchant of record, keeps its order and payment records under its own
retention. Deleting the account deletes the Polar customer whose external id
is the account's id and asks Polar to anonymise its email and name
(`utils/billing.py`, `delete_customer` with `anonymize=True`).

## Connected apps: the remote connector's sign-in

Only while `DOCIST_MCP_REMOTE` is on (off by default, `app.py:303`), with
`DOCIST_BASE_URL` set, can an AI assistant's app sign in to a Docist
account; `/privacy` shows its Connected apps section only then, and with it
off all four tables stay empty. What they hold, and the lifetimes the sign-in follows
(`OAUTH_TTL`, `OAUTH_EXPIRED_KEPT`, `OAUTH_UNAPPROVED_TTL`,
`models.py:338-350`; constants, no env var):

**Grants.** One `oauth_grants` row per Allow (`models.py:385-413`): the
user id, the app (`client_pk`), the redirect URI the Allow sent the person
back to, scope, resource, `created_at` and `last_used_at`. `last_used_at` is
stamped at each refresh and call; a grant unused for 30 days counts as
disconnected, and the connector's janitor (`mcp_remote/oauth.py`, `sweep`)
deletes it. A disconnected, revoked or reset grant is deleted with its
codes and tokens, not kept as a revoked row. An account keeps at most 20:
the next Allow deletes the least recently used. An Allow whose code was
never redeemed leaves a grant with nothing in it, deleted with its code a
day after the code expired.

**Codes and tokens.** `oauth_codes` and `oauth_tokens` rows
(`models.py:416-452`) hold only the sha256 of each code or token, never the
raw value, with its grant, expiry and use time (a code also keeps its
redirect URI and PKCE challenge; a token its kind, resource and scope). A code
is usable for 5 minutes, an access token for 1 hour, a refresh token for 30
days from its issue, each refresh issuing a new one. Expired rows are
deleted a day after they expire.

**App registrations.** `oauth_clients` rows (`models.py:353-382`): the client
id, the sha256 of a confidential app's secret, the auth method, the name the
app declared, its redirect URIs, and `created_at`, `approved_at`,
`last_authorize_at` and `last_grant_at`. They describe an app, not a person.
Any app may register (`POST /oauth/register`, `mcp_remote/clients.py`). One
no Allow has approved is deleted after 24 hours, and at most 10,000 of those
are kept: a registration into a full store deletes the oldest one nobody is
signing in with. An approved one is deleted once it has had no live grant for
`DOCIST_DATA_RETENTION_DAYS` (default 90); with that setting at 0 (cleanup
off) it is kept.

**Order.** Every transaction that deletes from more than one of these
tables takes them tokens, codes, grants, then clients
(`CONNECTOR_DELETE_ORDER`, `utils/retention.py:48`), after the tables of
`DELETE_ORDER` when it touches those too, so no two of them deadlock.

## Files for an assistant: `files/`

Only while `DOCIST_MCP_REMOTE` is on (as for Connected apps above); with it
off `/files` is a 404, the folder stays empty and `/privacy` leaves out its
Files for your assistant section.

**What.** A connected app can't read a person's disk, so the files its
tools work on are kept here: what the person uploads on `/files`, and each
result a tool call makes. Each file is one `connector_files` row
(`models.py:462`, `ConnectorFile`): a 32-hex id (128 random bits), the user
id, the file's name as uploaded or as the tool named it (path parts and
control characters removed), its size, its kind (`upload` or `result`),
`created_at` and `expires_at`. The file itself is stored under its id, so
the name on disk says nothing about it (`mcp_remote/files.py`). Uploads are
sniffed as the API sniffs its uploads and must have an extension some tool
takes. An account keeps at most 50 files and 500 MB, the store 4 GB in all
(`FILES_ACCOUNT_FILES`, `FILES_ACCOUNT_BYTES`, `FILES_STORE_BYTES`, config
keys with the defaults at the top of `mcp_remote/files.py`).

**Who sees it.** Only the signed-in owner, on `/files` (list, download,
delete; `routes/files.py`), and the apps the owner connected, through their
tokens. Any other signed-in account gets the same 404 for an id as for one
that never existed. A visitor who isn't signed in and follows a file link
(`/files/<id>`) is sent to sign in (`/login?next=...`) before any lookup,
the same redirect for every id, real, unknown or malformed, and comes back
to the link once signed in, where only the owner gets the file. `/files`
reads no API key or app token, so a request carrying one and no session
gets that same sign-in redirect. A tool's result goes back to the app that
called it, which keeps it under its own terms.

**Where.** `FILES_FOLDER` = `files/` (`app.py:257`), and the
`connector_files` table. While one of an account's tool calls runs, an
empty lock file `files/.lanes/<user id>.call` holds its place, so the
account runs one call at a time (`mcp_remote/inprocess.py`); it holds
nothing else and is removed when the call ends.

**How long.** A file expires `DOCIST_OUTPUT_MAX_AGE_MINUTES` after it
arrives (default 1440, 24 hours: as long as the website keeps its
results), and is gone for every reader from then. The time is stamped on
the row as `expires_at` when the file arrives: a new value applies to
files that arrive afterwards, and files already stored keep the expiry they
were given. `/privacy` says so, and `/files` lists each file's own time. The files janitor
(`mcp_remote/files.py`, `sweep`, run at most every 5 minutes on the next
request) deletes expired rows and then their files, rows whose file is
missing (a redeploy empties `files/`, as it does `output/` and `staging/`),
and any file no row names once it is 15 minutes old (a writer that died,
or an account deletion whose last step failed). It lists `files/` before
it deletes anything: when the folder can't be listed, that run deletes
nothing and logs an error, so a row is dropped as lost only when a listing
that worked doesn't name its file. It locks the rows it deletes in id
order and passes over rows an account deletion holds, leaving them to it,
so the two never wait on each other in turn. Deleting a file on `/files`
removes its row and then the file at once.

## Deleting an account

The account page's **Delete my account** (`POST /account/delete`, password
typed again) and `flask --app app delete-user EMAIL` run the same function,
`utils/account_deletion.py`, `delete_account`:

1. It locks the user's row, the lock the Polar webhook also takes, and holds
   it to the commit, so no webhook event for the user is applied meanwhile.
2. With billing on, it revokes a subscription that has not ended, then
   deletes the Polar customer (anonymised). If Polar refuses either, nothing
   is deleted. With billing off, a user with any subscription row is refused.
3. One transaction deletes the user's `api_keys`, `email_tokens` and `u:<id>`
   `usage` rows (in the cleanup's `DELETE_ORDER`), its connected apps'
   `oauth_tokens`, `oauth_codes` and `oauth_grants` rows and its
   `connector_files` rows (`utils/connector_data.py`,
   `remove_user_connector_data`, which locks the user's file rows in id
   order and reads their files' paths before it deletes them), its `billing_subscriptions` row, then the `users` row. Sessions,
   API keys and connected apps stop working with it.
4. After the commit it removes the user's results in `output/` and Packet
   Builder entries in `staging/` (by the user's owner tag), and the user's
   files in `files/` (by the paths step 3 read), best effort; what it misses
   expires on the usual schedule, and the files janitor removes any file in
   `files/` that no row names.

What stays: `usage` rows under a hashed IP (no user id; the cleanup removes
them), the `oauth_clients` registrations of apps the user had connected (they
hold nothing about the user; each one's `last_grant_at` is stamped so its
own deletion rule counts from then), results and staged files made while signed out (they belong to the
browser session), `billing_webhook_events` and `billing_pending_revokes`
(no user id), throttle memory until its window passes, mail already sent,
server logs, the visitor's browser storage, and Polar's orders and payments.
A webhook that arrives later for the deleted account matches no user; one
for a subscription still charging revokes it (Billing, above).

## Email sends

**What.** Sign-up and "resend" send a verify email; "forgot password" sends a
reset email. Each carries the recipient's address and a link with a live,
single-use token (`routes/auth.py:181-216`).

**Where it goes**, by `DOCIST_EMAIL_BACKEND` (`utils/mailer.py:54-55`):

- `console` (the default): the recipient, subject and full body, link
  included, are written to the server log at WARNING
  (`utils/mailer.py:83-86`). Anyone who can read the log can use the link
  until it expires or is used.
- `smtp`: handed to the SMTP server in `DOCIST_SMTP_HOST`
  (`utils/mailer.py:89-117`).
- `resend`: sent to Resend's API, `https://api.resend.com/emails`
  (`utils/mailer.py:42`, `120-142`). Resend then holds the address and the
  message under its own retention.

Deleting an account sends one last email to its address, saying what was
deleted and whether a subscription was cancelled, and naming the contact
address (`utils/account_deletion.py`, `send_goodbye`).

Every email ends with one footer line saying how to stop all email from
Docist (delete the account) and the contact address (`utils/mailer.py`,
`footer`).

**Also logged.** A failed send logs one line naming the message kind
(`verify`, `reset`, `goodbye`), the backend and the error's type (with the
HTTP status for a Resend error), never the recipient's address and never the
error's own text, which can echo the address (`utils/mailer.py`, `send`).
With the `console` backend the deletion email, address included, is written
to the log like every other email.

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
  (`utils/staging.py:808-809`).
- A failed usage count: the metering subject, i.e. `u:<user id>` or a hashed
  IP (`utils/metering.py:148`). A failed take-back of a connector call's
  operation logs the database error (`utils/metering.py:166`).
- A connector tool call whose files failed on disk (an upload gone or
  unreadable, a result that could not be written): the tool's name, the
  stage and the error code, never a path, file name or account
  (`mcp_remote/tools.py`, `_log_file_error`).
- A failed Polar call (billing): for a checkout or a Manage billing
  session, the account's user id; for a revoke, the Polar subscription id;
  in each case only the error's type and HTTP status, never Polar's error
  text, which can echo the email (`utils/billing.py`, `failure`). A failed
  delete of a deleted account's Polar customer names no account, and an
  event for a subscription with no live account behind it logs the
  subscription id and status, never its external id (a deleted account's
  user id).
- Deleting an account: its user id, once when it is deleted, or when Polar
  or the database refused and it was not (`utils/account_deletion.py`).
- A failed email: its kind, backend and error type, never the address
  (Email sends, above).
- Console-backend emails, above.

## What Docist does not do

No analytics, tracking pixels, third-party scripts or ad networks. Fonts are
served from `static/fonts/` (`templates/_head.html` preloads one,
`static/style.css` holds the `@font-face` rules) and SortableJS from
`static/vendor/` (`templates/packet.html`), so a visitor's browser contacts no
other host when a page loads; `tests/backend/test_no_third_party_requests.py`
checks every page. The only outbound calls the server
makes with personal data are the email send above and, with billing on, the
account id and email address sent to Polar (Billing, above).
