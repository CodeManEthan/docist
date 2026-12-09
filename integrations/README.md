# Docist's MCP engine

This folder holds the engine behind Docist's assistant integrations: one
description of every Docist tool, and a local MCP server that runs those
tools against Docist's REST API. It is a developer tool and test harness that
lives in Docist's repository. It is not published as a package, and nobody is
meant to install it from here to use Docist. People will use Docist from
their assistant through the connector on Docist's own server, where they sign
in with their Docist account.

- **`mcp/src/docist_mcp/catalog.py`**: the tool catalog. For each tool it holds
  the name, title, description, annotations, option schemas and the
  `/api/v1` form the tool sends. It uses the standard library only, so the
  Docist app can load it by path. Every MCP server Docist has builds its tools
  from it and defines none of its own; a new operation or option is one edit
  here.
- **`mcp/`**: the local stdio MCP server (`docist-mcp`), built from the
  catalog. It reads the local files it is given, sends them to `/api/v1`, and
  writes each result next to the first input file. It never overwrites a
  file: a clash becomes `name-2.pdf`, `name-3.pdf` and so on.
- **`skill/docist/`**: the skill that tells an assistant which tool fits
  which request, how to order files for a packet, and what to say for each
  error.

Nothing here changes the Docist server: the local server talks to the same
`/api/v1` any script would (see `/api` on a Docist site).

## Tools

Every `/api/v1` operation has a tool except Protect and Unlock, whose
passwords would pass through the assistant's chat. The catalog's `EXCLUDED`
list holds those two with that reason, and a test in the app's suite fails
if an operation is added to `routes/api.py` with neither a tool nor an
exclusion.

| Tool | Docist endpoint | Accepts |
|---|---|---|
| `docist_merge` | `POST /api/v1/merge` | PDF, Word (.docx), Markdown, HTML, TXT, RTF, CSV, XLSX, PNG, JPG, GIF, BMP, WebP, TIFF, HEIC/HEIF, SVG |
| `docist_packet` | `POST /api/v1/packet` | The same types as merge, arranged into sections with a cover, dividers and a contents page |
| `docist_convert` | `POST /api/v1/convert` | One file of any type in the conversion matrix (`GET /api/v1/formats`) |
| `docist_extract_pages` | `POST /api/v1/pages/extract` | PDF |
| `docist_remove_pages` | `POST /api/v1/pages/remove` | PDF |
| `docist_rotate_pages` | `POST /api/v1/pages/rotate` | PDF |
| `docist_split` | `POST /api/v1/pages/split` | PDF (result is a .zip) |
| `docist_compress` | `POST /api/v1/pages/compress` | PDF |
| `docist_ocr` | `POST /api/v1/pages/ocr` | PDF (needs Tesseract on the server) |
| `docist_extract_text` | `POST /api/v1/export` (`operation=text`) | PDF |
| `docist_export_images` | `POST /api/v1/export` (`operation=images`) | PDF (result is a .zip) |
| `docist_booklet` | `POST /api/v1/print/booklet` | PDF |
| `docist_n_up` | `POST /api/v1/print/nup` | PDF |
| `docist_watermark` | `POST /api/v1/watermark` | PDF |
| `docist_header_footer` | `POST /api/v1/stamp/header-footer` | PDF |
| `docist_bates_numbers` | `POST /api/v1/stamp/bates` | PDF |

Each successful call costs one operation from the daily allowance, the same
as using the website.

## Settings

The local server reads three environment variables. Their names differ from
the app's own settings on purpose: the app's `DOCIST_BASE_URL` and
`DOCIST_MAX_UPLOAD_MB` mean other things, and the local server reads neither.

| Variable | Default | Meaning |
|---|---|---|
| `DOCIST_SERVER_URL` | `https://docist.app` | The Docist server to call, e.g. `http://localhost:5010` for one running locally |
| `DOCIST_API_KEY` | (none) | A key from that server's `/account` page. Without one, calls go keyless and work where the server allows them, at its guest limit |
| `DOCIST_TIMEOUT` | `180` | Seconds to wait for one call |

There is no upload limit on this side. The limit depends on the account's
plan and the endpoint, so the server's 413 decides, and its message is passed
on.

The client never follows a redirect. The key is sent only in the
`Authorization` header and is scrubbed from every error text, even one the
server echoes back.

## Errors

Each failure is one line a person can act on: a missing or refused key points
at `/account`; the daily limit gives the API's own message and the reset time
from `Retry-After`; the per-IP rate limit says how long to wait; a file too
large, an unsupported type, an unreachable server, a timeout and a server
error each have their own wording. Missing paths, folders, unreadable files
and the wrong type are refused before anything is uploaded.

## Development

From a checkout of this repository:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt -e "integrations/mcp[test]"
.venv/bin/python -m pytest integrations/mcp/tests -q
```

The tests start the Docist app from this repository on a local port with a
throwaway SQLite database and test accounts, run every tool end to end
against the sample files in `static/samples/`, check each error case and that
the key appears in no output, check that the server's tools are the
catalog's, and drive the server once over real stdio. `test_remote_e2e.py`
runs a second copy of the app with the remote connector on, behind a small
reverse proxy (`proxy.py`) that claims https and rewrites `Host`, and drives
it with the official MCP SDK's client as an assistant would: discovery from
the 401, registration, sign-in and consent, tool calls on a file uploaded to
`/files`, refresh, and revocation. CI runs them in their own job, with
Tesseract and Ghostscript installed. The checks of the catalog against the
API (`tests/backend/test_mcp_catalog.py`) and the connector's identity tests
under gunicorn (`tests/backend/test_connector_gunicorn.py`) run with the
app's own suite.

To try the local server by hand against a Docist running on your machine,
run `docist-mcp` from that virtual environment with `DOCIST_SERVER_URL` set:
it speaks MCP over stdio and waits silently for input.

The server's dependencies are pinned in `mcp/pyproject.toml` and are not part
of the app's `requirements.txt`.
