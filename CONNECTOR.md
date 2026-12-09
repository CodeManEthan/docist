# The remote connector: turning it on, checking it, listing it

For the operator. How to switch on the connector that lets an AI assistant
(Claude, ChatGPT, a coding agent) use Docist through a person's own account,
how to check it, what to enter in each directory's submission form, and how to
make and retire a test account for a directory's reviewers.

The settings are described in DEPLOYMENT.md's Launch settings table
(`DOCIST_MCP_REMOTE`, `DOCIST_MCP_URL`, `DOCIST_BASE_URL`,
`DOCIST_CONTACT_EMAIL`); what the connector stores is in docs/DATA.md.

## What is where

| Address | What it is |
|---|---|
| `https://mcp.docist.app/mcp` | The connector's endpoint. Every listing and every setup step uses this address, and every connected app's tokens are bound to it, so it never changes once listed. |
| `https://mcp.docist.app/.well-known/oauth-protected-resource/mcp` | Tells an app where to sign in. |
| `https://docist.app/.well-known/oauth-authorization-server` | The sign-in server's metadata (issuer `https://docist.app`). |
| `https://docist.app/connect` | The setup page: the address, steps for each assistant, the tools, how files reach them, and the privacy, terms and contact links. It is the documentation URL the directories ask for. |
| `https://docist.app/files` | Where a person uploads files for their assistant and downloads its results. |
| `/account`, Connected apps | Where a person sees and disconnects their apps. |

While the switch is off, every one of these is the ordinary 404 and no page
links to `/connect`.

## Before turning it on

Turn it on only once all of these are done:

1. An independent security review of the connector's sign-in data, sign-in
   server, `/files` store and endpoint, by someone who didn't build them.
2. The connector's identity tests pass under gunicorn on Railway's own image.
3. A live connection from Claude (a custom connector) and from ChatGPT (a
   custom MCP server), each through sign-in, a tool call and a token refresh.
   Their servers make the connection, not your computer, so this runs against
   an internet-reachable test copy of Docist with the switch on there and its
   own `DOCIST_BASE_URL`. Delete the test's connected apps and accounts when
   it ends. In the Claude test, follow the Claude row on `/connect` word for
   word and fix the row where Claude shows something else. Its steps come from
   Claude's help article: on Free, Pro and Max the steps end at Add and the
   connector is switched on from a chat's + menu, under Connectors; on Team and
   Enterprise an owner adds it and each member clicks Connect. Test the kind of
   account you can, and say in the row's `how` which one that was.
4. You have reviewed the privacy page's Connected apps and Files for your
   assistant paragraphs.
5. docist.app is live.

## Turning it on

1. DNS: point `mcp.docist.app` at the Railway service that serves
   `docist.app` (a CNAME), and add `mcp.docist.app` as a custom domain on that
   same service. It is the same app, not a second service.
2. Railway variables, then redeploy:

   ```
   DOCIST_BASE_URL=https://docist.app
   DOCIST_MCP_URL=https://mcp.docist.app/mcp
   DOCIST_CONTACT_EMAIL=support@docist.app
   DOCIST_MCP_REMOTE=1
   ```

3. The start log says `Remote connector on, issuer https://docist.app, MCP
   endpoint https://mcp.docist.app/mcp.` If it says `Remote connector off`, the
   rest of that line names the setting to fix.

## Checking it

Run these, one at a time:

```
curl -i -X POST https://mcp.docist.app/mcp
curl https://mcp.docist.app/.well-known/oauth-protected-resource/mcp
curl https://docist.app/.well-known/oauth-authorization-server
curl -i https://docist.app/mcp
curl -i https://mcp.docist.app/connect
```

- The first is `401` with `WWW-Authenticate: Bearer resource_metadata="https://mcp.docist.app/.well-known/oauth-protected-resource/mcp", scope="docist"`.
- The second names `https://mcp.docist.app/mcp` as its resource,
  `https://docist.app` as its authorization server, and `offline_access` among
  its scopes (ChatGPT needs that scope to refresh).
- The third gives issuer `https://docist.app`.
- The last two are `404`: the endpoint answers only on `mcp.docist.app`, and
  the sign-in and pages only on `docist.app`.
- `https://docist.app/connect` opens, and every page's footer links to it.

Then connect one coding agent end to end, signed in to a verified account of
your own:

```
claude mcp add --transport http --scope user docist https://mcp.docist.app/mcp
claude mcp login docist
```

Ask it to list your Docist files, upload one at `/files`, and ask it to
convert that file. The result appears on `/files`, and the call shows on
`/account` as one operation.

## Turning it off

Remove `DOCIST_MCP_REMOTE` (or set it to `0`) and redeploy. Every connector
address is a 404 again and `/connect` and its footer link disappear. Connected
apps and files stay in the database and expire on their own schedule (30 days
unused for a connection; files as long as results); a person who deletes their
account takes theirs with it.

## The setup page's rows

The steps for each assistant are the `HARNESSES` rows in `routes/connect.py`.
Each says how it was checked and on what date; a row nobody could check is
marked unverified and gives only the address.

- **When a listing goes live**, set that row's `listed=True` (and the rows that
  share the listing: Claude and Claude Code share Anthropic's; ChatGPT and
  Codex share OpenAI's). The page then offers the directory first and the
  address second.
- **When an assistant changes its commands**, re-run the row's steps against a
  Docist with the connector on (a local copy is enough for the coding agents:
  `DOCIST_MCP_REMOTE=1` and `DOCIST_BASE_URL=http://localhost:<port>`; each
  CLI's list command then reports that Docist needs sign-in), and update
  `checked_on` and `how`.
- **Coding agents covered** are every one Moxi supports (Claude Code, Codex,
  OpenCode, Grok Build, Muse Code, Antigravity), plus GitHub Copilot CLI.
  Antigravity's CLI can't be run by an agent under Google's terms, so its row
  follows its documentation only.

## Directory submissions

Nothing here is submitted yet. The Claude and OpenAI listings are of the
Docist plugin, which lives in a separate, open plugin repository holding the
skill and a pointer to the address above; it is not this repository. The
values every form asks for:

| Field | Value |
|---|---|
| Server URL | `https://mcp.docist.app/mcp` |
| Documentation URL | `https://docist.app/connect` |
| Privacy policy URL | `https://docist.app/privacy` (publish it first: `DOCIST_LEGAL_DRAFT=0`) |
| Terms URL | `https://docist.app/terms` |
| Support contact | `support@docist.app` |
| Website | `https://docist.app` |
| Authentication | OAuth 2.1 with PKCE (S256) and dynamic client registration; no client secret to enter, no API key, no headers |
| Tools | Every Docist operation except Protect and Unlock, plus `docist_list_files`; each has a title and read-only, destructive and open-world hints (only `docist_list_files` is read-only; none is destructive) |
| What a person needs | A Docist account with a verified email; the free plan works within its daily limit |
| Reads or writes | Both: it reads the files the person uploads to `/files` and writes its results there |

### Anthropic: Connectors Directory

Read 2026-12-09 at <https://claude.com/docs/connectors/building/submission>.
Submit at <https://claude.ai/directory/manage>, **Submit new**, **MCP
connector** (the plugin itself goes through **Submit a plugin**). Any paid
Claude plan can submit. Before submitting, add the address as a custom
connector in Claude and call every tool from a conversation; the last step
asks you to confirm that. The steps:

1. Connection: the server URL; one URL for everyone.
2. Tools: synced from the server; nothing should be flagged.
3. Listing: name (up to 100 characters), one-liner (up to 200), description
   (up to 2,000), one to five categories, documentation URL, privacy policy
   URL, support contact, icon, and the listing's URL slug, which is permanent.
4. Use cases: the main ones, "a Docist account with a verified email", and
   reads and writes.
5. Company: name, website, and your contact for review updates.
6. Authentication: sign-in required; OAuth. Leave Anthropic-held client
   credentials empty: Claude registers itself.
7. Data handling: Docist's own API; no health data, no sponsored content.
8. Test & launch: confirm you ran every tool. Put no credentials in the
   portal; for a Verified review a reviewer asks for test access by email
   (see the test account below).
9. Compliance: the seven acknowledgments.

### OpenAI: ChatGPT and Codex

Read 2026-12-09 at <https://developers.openai.com/plugins/deploy/app-review>.
Submit at <https://platform.openai.com/plugins>: upload the plugin ZIP (its MCP
manifest names the server URL and OAuth), **Scan Tools**, fill in the form and
**Submit for review**. Before that, verify your identity in the OpenAI Platform
Dashboard under the name you publish as. The form asks for the plugin's name,
logo and description, the tools (justify each tool's hints), company and
privacy policy URLs, test prompts with their expected responses (all must pass
on ChatGPT and Codex), and a test account's email and password.

### Grok Build Marketplace, Antigravity's MCP Store, awesome-copilot

Their submission steps were not read for this file. Read each one's own guide
when the plugin repository is ready, and add its fields here.

## A test account for reviewers

OpenAI's reviewers sign in with no further setup: no email verification, no
second factor, not expired. Make one account per directory, on the live site,
once the connector is on:

1. Sign up at `https://docist.app/signup` with an address you control, such as
   `reviewers+openai@<your domain>`, and a long random password.
2. Mark it verified without the email round trip, from a shell on the
   service:

   ```
   flask verify-user reviewers+openai@<your domain>
   ```

3. Give it something to work on: sign in, open `/files` and upload the sample
   files from `static/samples/`. Files expire with results (24 hours by
   default), so upload them again right before a review.
4. Enter the address and password in the directory's form, or send them to
   the reviewer who asks. Never commit them.

Retire it when the review is over (or the listing is rejected and abandoned):

```
flask delete-user reviewers+openai@<your domain>
```

That deletes the account with its connected apps, tokens and files. Make a
fresh one for the next review.
