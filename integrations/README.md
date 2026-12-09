# Docist in Claude

Use Docist from inside Claude: say "merge these three files into a packet" and
Claude does it through your own Docist account. Two pieces:

- **`mcp/`**: a local MCP server (`docist-mcp`). It runs on your computer,
  reads only the files Claude names, sends them to Docist's REST API with your
  API key, and writes each result next to the first input file. It never
  overwrites a file: a clash becomes `name-2.pdf`, `name-3.pdf` and so on.
- **`skill/docist/`**: a Claude Code skill that tells Claude when to use these
  tools, which one fits which request, how to order files for a packet, and
  what to say when you hit your daily limit.

Nothing here changes the Docist server; it talks to the same `/api/v1` any
script would (see `/api` on your Docist site).

The tools' names, descriptions and options live in one catalog,
`mcp/src/docist_mcp/catalog.py`, which the Docist app also serves from its
remote MCP endpoint (`/mcp`, off by default; see `CONNECTOR.md` at the top of
the repository). The remote tools take file ids instead of local paths.

## Tools

| Tool | Docist endpoint | Accepts |
|---|---|---|
| `docist_merge` | `POST /api/v1/merge` | PDF, Word (.docx), Markdown, HTML, TXT, RTF, CSV, XLSX, PNG, JPG, GIF, BMP, WebP, TIFF, HEIC/HEIF, SVG |
| `docist_convert` | `POST /api/v1/convert` | One file of any type in the conversion matrix (`GET /api/v1/formats`) |
| `docist_extract_pages` | `POST /api/v1/pages/extract` | PDF |
| `docist_extract_text` | `POST /api/v1/export` (`operation=text`) | PDF |
| `docist_split` | `POST /api/v1/pages/split` | PDF (result is a .zip) |
| `docist_ocr` | `POST /api/v1/pages/ocr` | PDF (needs Tesseract on the server) |
| `docist_booklet` | `POST /api/v1/print/booklet` | PDF |
| `docist_watermark` | `POST /api/v1/watermark` | PDF |

Each successful call costs one operation from your daily allowance, the same
as using the website.

## 1. Get an API key

1. Open your Docist site, e.g. <https://docist-production.up.railway.app>, and
   sign up (or sign in). Click the link in the verification email: only
   verified accounts can create keys.
2. Go to **Account** (`/account`), find **API keys**, give the key a label such
   as "Claude on my laptop" and click **Create API key**.
3. Copy the key straight away. It is shown once; Docist stores only a hash. If
   you lose it, revoke it on the same page and create another.

Keep the key out of chats, screenshots and shared config. The MCP server never
prints it or puts it in an error message.

Where a server allows keyless API calls (the public demo does, at its guest
limit of 30 operations a day per IP address), you can leave
`DOCIST_API_KEY` out to try things; a key gives you your account's limit.

## 2. Install

You need [uv](https://docs.astral.sh/uv/) (for `uvx`) or
[pipx](https://pipx.pypa.io/), and Python 3.11 or newer. Linux, macOS and
Windows all work: the server is plain Python and HTTP.

Settings come from environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `DOCIST_API_KEY` | (none) | Your key from `/account` |
| `DOCIST_BASE_URL` | `https://docist-production.up.railway.app` | Your Docist server, e.g. `http://localhost:5010` for a local one |
| `DOCIST_TIMEOUT` | `180` | Seconds to wait for one call |
| `DOCIST_MAX_UPLOAD_MB` | `50` | Refuse uploads bigger than this before sending. The server's limit is 50 MB, or 90 MB of PDFs and Word files to merge and convert on a paid plan; set `90` if that's you |

The examples use a clone of this repository at `/path/to/docist`. Instead of a
clone, `uvx` can take the package from GitHub:
`uvx --from "git+https://github.com/CodeManEthan/docist#subdirectory=integrations/mcp" docist-mcp`.

### Claude Code

```bash
claude mcp add docist --scope user \
  --env DOCIST_API_KEY=your-key-here \
  --env DOCIST_BASE_URL=https://docist-production.up.railway.app \
  -- uvx --from /path/to/docist/integrations/mcp docist-mcp
```

`--scope user` makes it available in every project; leave it out to add it to
the current project only. Check it with `claude mcp list`, or `/mcp` inside
Claude Code.

With pipx instead of uvx:

```bash
pipx install /path/to/docist/integrations/mcp
claude mcp add docist --scope user --env DOCIST_API_KEY=your-key-here -- docist-mcp
```

Then install the skill, so Claude knows when and how to use the tools:

```bash
mkdir -p ~/.claude/skills
cp -r /path/to/docist/integrations/skill/docist ~/.claude/skills/
```

(Or copy it into a project's `.claude/skills/` to use it in that project only.)

### Claude Desktop

Open **Settings → Developer → Edit Config**, which opens
`claude_desktop_config.json`:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

Add Docist under `mcpServers` (keep any servers already there):

```json
{
  "mcpServers": {
    "docist": {
      "command": "uvx",
      "args": ["--from", "/path/to/docist/integrations/mcp", "docist-mcp"],
      "env": {
        "DOCIST_API_KEY": "your-key-here",
        "DOCIST_BASE_URL": "https://docist-production.up.railway.app"
      }
    }
  }
}
```

Use the full path to `uvx` (`which uvx`, or `where uvx` on Windows) if Claude
Desktop can't find it; it doesn't read your shell's `PATH`. With pipx, set
`"command"` to the full path of `docist-mcp` and drop `"args"`. Quit and
reopen Claude Desktop; the Docist tools appear under the tools (hammer) menu.

## A worked example

In `~/Documents/lease` you have `cover-letter.docx`, `pay-stubs.pdf` (6 pages)
and `references.md`. In Claude:

> Merge the cover letter, pay stubs and references in ~/Documents/lease into one
> packet called rental-application.pdf, A4 paper.

Claude calls:

```json
{
  "name": "docist_merge",
  "arguments": {
    "paths": [
      "/Users/sam/Documents/lease/cover-letter.docx",
      "/Users/sam/Documents/lease/pay-stubs.pdf",
      "/Users/sam/Documents/lease/references.md"
    ],
    "output_name": "rental-application.pdf",
    "paper": "a4"
  }
}
```

and gets back:

```json
{
  "output_path": "/Users/sam/Documents/lease/rental-application.pdf",
  "summary": "Merged 3 files: wrote rental-application.pdf (412.7 KB). 48 Docist operations left today."
}
```

The packet has page numbers and one bookmark per file. "Now stamp it DRAFT"
runs `docist_watermark` on it and writes `rental-application-watermarked.pdf`
beside it.

## Troubleshooting

| You see | What to do |
|---|---|
| "Docist needs an API key" | Set `DOCIST_API_KEY` in the server's config (above) and restart Claude Code or Claude Desktop |
| "Docist did not accept the API key" | The key is wrong or was revoked. Create a new one at `/account`, update the config, restart |
| "Daily limit reached ... Operations reset at ... UTC" | You've used today's operations; they reset at midnight UTC. Verify your email for the free-account limit, or wait |
| "rate-limiting requests from this address" | Too many calls in a minute. Wait the number of seconds given |
| "File too large" | Under 50 MB per call (90 MB of PDFs and Word files to merge and convert on paid plans). Merge in batches, or compress big PDFs in Page Tools first |
| "Unsupported file type" | The error lists what that tool accepts. Convert the file first (`docist_convert`), or use a PDF |
| "Can't reach Docist at ..." | Check your connection and `DOCIST_BASE_URL` (no trailing `/api`) |
| "did not answer within N seconds" | Big jobs take time. Retry, send fewer files, or raise `DOCIST_TIMEOUT` |
| "OCR requires Tesseract and Ghostscript" | The Docist server you're using has no Tesseract installed; the Docker image includes it |
| The tools don't show up | Run `claude mcp list`, or check Claude Desktop's MCP log (Settings → Developer). Run `uvx --from /path/to/docist/integrations/mcp docist-mcp` in a terminal: it should wait silently for input (Ctrl+C to stop). An error there is the real problem |

## Development

```bash
cd /path/to/docist
python -m venv .venv
.venv/bin/pip install -r requirements.txt -e "integrations/mcp[test]"
.venv/bin/python -m pytest integrations/mcp/tests -q
```

The tests start the Docist app from this repository on a local port with a
throwaway database and test accounts, run every tool end to end against the
sample files in `static/samples/`, check each error case, and drive the server
once over real stdio. The MCP server's own dependencies are pinned in
`mcp/pyproject.toml` and are not part of the app's `requirements.txt`.
