# Docist as a remote connector

Docist can serve its tools to AI assistants as a **remote MCP server**: one URL,
`https://<your host>/mcp`, that Claude, ChatGPT, Cursor and other MCP clients
connect to. Each person signs in with their own Docist account on a consent
page Docist serves itself; nothing is installed on their computer and no API key
is copied around. This is the shape the assistants' public directories list.

It is **off by default**. Until you turn it on, every route below answers 404 and
the site behaves exactly as before.

This page covers turning it on, checking it works, what to enter in each
directory's submission form, and the reviewer test account the directories ask
for. Listing and submitting are yours to do; nothing here contacts a directory.

## What it adds

| URL | What it is |
|---|---|
| `POST /mcp` | The MCP endpoint (Streamable HTTP). Bearer token required. |
| `GET /.well-known/oauth-protected-resource/mcp` | Protected resource metadata (RFC 9728). Also at `/.well-known/oauth-protected-resource`. |
| `GET /.well-known/oauth-authorization-server` | Authorization server metadata (RFC 8414). |
| `POST /oauth/register` | Dynamic client registration (RFC 7591). |
| `GET /oauth/authorize` | The consent page (uses the person's normal Docist session). |
| `POST /oauth/token` | Authorization code (PKCE S256) and refresh token grants. |
| `POST /oauth/revoke` | Token revocation (RFC 7009). |
| `/files` | The person's files for the connector: upload, download, delete. |
| `/account` | Gains a **Connected apps** list with a Disconnect button per app. |

Protocol: MCP revision **2026-07-28**, and the `initialize` handshake of
**2025-11-25**, **2025-06-18** and **2025-03-26** for clients that still use it.
Authorization follows the 2026-07-28 authorization specification (which kept the
2025-11-25 flow and added the `iss` parameter in the redirect).

### Tools

The same tools as the local server in `integrations/mcp`, with the same names,
descriptions and options, built from one shared catalog
(`integrations/mcp/src/docist_mcp/catalog.py`). The only difference is the file
argument: `file_id`/`file_ids` instead of a local path.

| Tool | Costs an operation |
|---|---|
| `docist_list_files` (lists the person's files and gives the upload link) | no |
| `docist_merge`, `docist_convert`, `docist_extract_pages`, `docist_extract_text`, `docist_split`, `docist_ocr`, `docist_booklet`, `docist_watermark` | yes, one per successful call |

### How files get in and out

A remote server can't read the person's disk, and today's assistants don't hand
an uploaded chat attachment's bytes to a remote MCP server in any common way.
So files live in the person's Docist account:

1. **In:** the person uploads on `https://<host>/files` (signed in). The
   assistant calls `docist_list_files` to see them, and tells the person the
   upload link when there is nothing there yet.
2. **Out:** every result is saved as a new file in the same place, and the tool
   returns its id, a one-line summary and a download link
   (`https://<host>/files/<id>`). The link works only for that person, signed in;
   anyone else gets a 404. Text results (e.g. `docist_extract_text`) also come
   back inline, so the assistant can read them.
3. **Chaining:** a result's id goes straight into the next tool, so "watermark
   it, then merge it with the cover" never leaves Docist.

Files are deleted after `DOCIST_OUTPUT_MAX_AGE_MINUTES` (24 hours by default), the
same as every other result, and a person can hold at most 50 at once. Uploads use
the normal upload size limit and are checked against their extension like every
other upload. Uploading costs no operation; only tool calls do.

## Turning it on

Set these on the service (Railway: the service's **Variables** tab) and redeploy:

| Variable | Value |
|---|---|
| `DOCIST_MCP_REMOTE` | `1` |
| `DOCIST_BASE_URL` | The public origin people use, exactly: `https://docist-production.up.railway.app`, or your own domain. `https://`, no path. |
| `DOCIST_COOKIE_SECURE` | `1` (already required in production) |
| `DOCIST_SECRET_KEY` | already set in production |
| `DATABASE_URL` | Postgres in production (already set): the connector's registrations and tokens live there. |

`DOCIST_BASE_URL` is the OAuth issuer and the audience every token is checked
against, so it must be the address clients reach, character for character in
scheme and host. It is never taken from a request's `Host` header. If it is unset,
not `https` (other than `localhost`), or has a path, the connector stays off and
the log says why at startup. If you later move to another domain, change it:
every token issued for the old address stops working and apps reconnect once.

The new tables (`oauth_clients`, `oauth_grants`, `oauth_codes`, `oauth_tokens`)
are created at startup like the others; nothing existing is altered.

### Check it after deploying

```bash
BASE=https://docist-production.up.railway.app

# 1. The 401 names the metadata:
curl -si -X POST $BASE/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | grep -i www-authenticate
#   WWW-Authenticate: Bearer resource_metadata="$BASE/.well-known/oauth-protected-resource/mcp", scope="docist"

# 2. Both documents answer 200 directly (no redirect) and name $BASE exactly:
curl -s $BASE/.well-known/oauth-protected-resource/mcp
curl -s $BASE/.well-known/oauth-authorization-server
```

Then connect a real client once, for example Claude: **Settings → Connectors →
Add custom connector**, URL `$BASE/mcp`. Sign in, Allow, and ask it to "list my
Docist files". The automated version of this whole check, through the official
MCP Python SDK and a reverse proxy, is
`integrations/mcp/tests/test_remote_e2e.py`.

## What to enter in a directory's submission form

The forms change; these are the facts they ask for. Wherever a form offers a
choice, pick the one in bold.

| Field | Value |
|---|---|
| Server / connector URL | `https://<host>/mcp` |
| Transport | **Streamable HTTP** (not SSE) |
| Authentication | **OAuth 2.1** (authorization code with PKCE) |
| Client registration | **Dynamic client registration** (RFC 7591). There is no client ID or secret to give them: each client registers itself. |
| Authorization server metadata | `https://<host>/.well-known/oauth-authorization-server` |
| Protected resource metadata | `https://<host>/.well-known/oauth-protected-resource/mcp` |
| Authorization endpoint | `https://<host>/oauth/authorize` |
| Token endpoint | `https://<host>/oauth/token` |
| Revocation endpoint | `https://<host>/oauth/revoke` |
| Scopes | `docist` |
| Redirect / callback URLs to allow | None needed: any https callback, `http://localhost` callback, or app scheme the client registers is accepted, then matched exactly. |
| Tools that only read | `docist_list_files` |
| Tools that write | the other eight: they create new files in the person's Docist account; none deletes or overwrites anything |
| Data retention | Uploaded files and results: 24 hours. Tokens: stored only as hashes; access tokens last 1 hour, refresh tokens 30 days and rotate on use. |
| Test account | see below |

If a directory insists on a **pre-registered** client instead of dynamic
registration, register one for them yourself with their callback URL and hand
over the `client_id` (and `client_secret`, if you ask for a confidential client)
privately:

```bash
curl -s -X POST https://<host>/oauth/register -H 'Content-Type: application/json' \
  -d '{"client_name":"<Directory name>","redirect_uris":["<their callback URL>"],
       "token_endpoint_auth_method":"client_secret_post",
       "grant_types":["authorization_code","refresh_token"]}'
```

The secret is shown once and stored only as a hash. A client nobody ever
approves is deleted after seven days, so do this close to the submission.

Cursor's `mcp.json` entry, for its listing or for testing:

```json
{ "mcpServers": { "docist": { "url": "https://<host>/mcp" } } }
```

## The reviewer test account

Directories ask for an account their reviewers can sign in with. Make a
dedicated one; never reuse yours, and never put its password in this
repository.

1. Sign up at `https://<host>/signup` with an address you control, e.g.
   `reviewer@<your domain>`, and a long random password.
2. Verify it. Click the emailed link, or on the server:
   `flask --app app verify-user reviewer@<your domain>`
   (Railway: the service's shell, or `railway run flask --app app verify-user …`).
3. So a reviewer can't run out of operations mid-review, give it a paid plan,
   which is unlimited: `flask --app app set-plan reviewer@<your domain> reviewer`.
   (Any plan other than `free` counts as paid.)
4. Sign in as the reviewer and upload the three sample files from
   `static/samples/` on the Files page, so tools work on the first try.
   Files expire after 24 hours: upload them again just before you submit, or
   tell the reviewers they can upload their own at `/files`.
5. Put the email and password only in the directory's private test-credentials
   field.
6. After the review, change the password, press **Disconnect** on each app on
   the reviewer's Account page, and set the plan back:
   `flask --app app set-plan reviewer@<your domain> free`.

## If a client says it can't connect

- **`DOCIST_BASE_URL` doesn't match** the URL in the client exactly (http vs
  https, `www.`, a custom domain vs the railway.app one). Every URL in both
  metadata documents is built from it.
- **The metadata redirects.** Both `.well-known` URLs must answer 200 directly;
  some clients don't follow redirects there. Check with `curl -si`.
- **The connector is off.** `/mcp` answering 404 means `DOCIST_MCP_REMOTE` is
  unset, or `DOCIST_BASE_URL` is unusable: the startup log says which.
- **The account isn't verified.** The consent page refuses unverified accounts.
- **Signed up during the flow.** Signing up lands on `/account`; start the
  connection again from the assistant.
- **Daily limit.** Tool calls past the limit come back as an error naming the
  reset time; the connection itself is fine.

## Security notes

- Tokens, codes and client secrets are stored only as sha256 hashes.
- Access tokens last an hour. Refresh tokens rotate on every use; presenting one
  that was already used revokes everything issued from that approval.
- An authorization code works once, for five minutes, only with its PKCE
  verifier (S256), its client and its redirect URI; presenting it twice revokes
  what the first use was given.
- A token is accepted only at the resource it was issued for (the `/mcp` URL).
- Resetting a password disconnects every app, as it revokes API keys.
- The consent page can't be framed, re-checks the whole request on Allow, and
  carries the CSRF token.
- `/mcp` and the OAuth endpoints apps call read no cookie, so CORS is open to any
  origin without credentials. Browser `Origin`s other than `https://…` or
  `http://localhost` get a 403 (DNS-rebinding protection the transport requires).
- Registration, authorization and the token endpoint are rate-limited, and
  `/mcp` per connection. These limits are per worker, like the login throttles.
