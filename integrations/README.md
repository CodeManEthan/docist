# Docist in your coding agent

Use Docist from inside a coding agent: say "merge these three files into a
packet" and the agent does it through your own Docist account. One MCP server
and one skill cover every agent below.

| Agent | MCP server | Instructions file | How it was tested here | Source (read 2026-12-09) |
|---|---|---|---|---|
| Claude Code | yes | yes (the skill in `skill/docist/`) | Ran the real CLI 2.1.340: `claude mcp add` and a project `.mcp.json` both load | [MCP](https://code.claude.com/docs/en/mcp), [skills](https://code.claude.com/docs/en/skills) |
| OpenAI Codex CLI | yes | reads Claude's (same `SKILL.md`, from `~/.agents/skills`) | Ran the real CLI 0.174.0: `codex mcp add`/`list`/`get`, and the skill appears in `codex debug prompt-input` | [config schema](https://github.com/openai/codex/blob/0861c8e3c48f/codex-rs/core/config.schema.json), [skill roots](https://github.com/openai/codex/blob/0861c8e3c48f/codex-rs/ext/skills/src/host_roots.rs) |
| Grok Build (xAI) | yes | reads Claude's (`~/.claude/skills` as is) | Ran the real CLI 1.0.106: `grok mcp doctor` started the server, handshake OK, 8 tools; also found the server in `~/.claude.json` and the skill in `~/.claude/skills` | [MCP](https://github.com/xai-org/grok-build/blob/2bdd1d6a6369/crates/codegen/xai-grok-pager/docs/user-guide/07-mcp-servers.md), [skills](https://github.com/xai-org/grok-build/blob/2bdd1d6a6369/crates/codegen/xai-grok-pager/docs/user-guide/08-skills.md) |
| Muse Code (Meta) | yes | reads Claude's (`~/.claude/skills` as is) | Docs only: config checked against the documented fields; the installer host was not reachable from here | [MCP](https://meta-models.github.io/muse-code-sdk/latest/guides/extend/mcp-servers/), [skills](https://meta-models.github.io/muse-code-sdk/latest/guides/extend/skills/) (read from the [gh-pages branch](https://github.com/meta-models/muse-code-sdk/tree/9ae97f5f219d)) |
| Google Antigravity | unverified | unverified | Not tested: meant to be docs only, but the docs site was not reachable from here; the CLI was deliberately not downloaded or run | [MCP](https://antigravity.google/docs/mcp) (not read) |
| OpenCode | yes | reads Claude's (`~/.claude/skills` as is) | Ran the real CLIs 2.4.6 and 1.19.6: `opencode mcp list` shows `docist connected`; 1.19.6 `debug skill` lists the skill | [MCP](https://github.com/anomalyco/opencode/blob/9a82d6927689/services/site/src/docs/content/mcp-servers.mdx), [skills](https://github.com/anomalyco/opencode/blob/9a82d6927689/services/site/src/docs/content/skills.mdx) |
| GitHub Copilot CLI | yes | reads Claude's (same `SKILL.md`, from `~/.copilot/skills`) | Ran the real CLI 1.0.123: `copilot mcp list`/`get` and `copilot skill list`; a project `.mcp.json` loads once the folder is trusted | [MCP](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers), [skills](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-skills) |

"Reads Claude's" means the agent loads `skill/docist/SKILL.md` unchanged, so
there is no separate copy per agent to keep in step. No agent here was signed
in; the tests above load the config and, where the CLI can, start the server.

The pieces:

- **`mcp/`**: a local MCP server (`docist-mcp`). It runs on your computer,
  reads only the files the agent names, sends them to Docist's REST API with
  your API key, and writes each result next to the first input file. It never
  overwrites a file: a clash becomes `name-2.pdf`, `name-3.pdf` and so on.
- **`skill/docist/`**: a skill (`SKILL.md`) that tells the agent when to use
  these tools, which one fits which request, how to order files for a packet,
  and what to say when you hit your daily limit.
- **`install/<agent>/`**: ready-made config snippets for each agent, the same
  blocks shown below.

Nothing here changes the Docist server; it talks to the same `/api/v1` any
script would (see `/api` on your Docist site).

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

### Where the skill goes, for every agent

The skill is the folder `skill/docist/`. Every agent that takes it reads the
same `SKILL.md`; only the folder it looks in differs. Two locations cover them
all:

| Copy `skill/docist/` into | Read by |
|---|---|
| `~/.claude/skills/` | Claude Code, Grok Build, Muse Code, OpenCode |
| `~/.agents/skills/` | Codex CLI, Copilot CLI, Grok Build, Muse Code, OpenCode |

If you use Claude Code together with Codex or Copilot, put it in both (or
symlink one to the other). Copilot also reads `~/.copilot/skills/`.

### OpenAI Codex CLI

```bash
codex mcp add docist \
  --env DOCIST_API_KEY=your-key-here \
  --env DOCIST_BASE_URL=https://docist-production.up.railway.app \
  -- uvx --from /path/to/docist/integrations/mcp docist-mcp
```

Or add this to `~/.codex/config.toml` (or a trusted project's
`.codex/config.toml`), from [`install/codex/config.toml`](install/codex/config.toml):

```toml
# Add to ~/.codex/config.toml (or a trusted project's .codex/config.toml).
[mcp_servers.docist]
command = "uvx"
args = ["--from", "/path/to/docist/integrations/mcp", "docist-mcp"]
env = { DOCIST_API_KEY = "your-key-here", DOCIST_BASE_URL = "https://docist-production.up.railway.app" }
```

Codex hands the server only what you list: values in `env`, and with
`env_vars = ["DOCIST_API_KEY"]` instead, the variable of that name from the
shell Codex was started in. Check with `codex mcp list`.

Skill: Codex does not read `~/.claude/skills`. Copy the folder to
`~/.agents/skills/` (or a repository's `.agents/skills/`):

```bash
mkdir -p ~/.agents/skills
cp -r /path/to/docist/integrations/skill/docist ~/.agents/skills/
```

### Grok Build (xAI)

If Docist is already in Claude Code at user scope (`claude mcp add --scope
user`, above), Grok picks it up from `~/.claude.json` and the skill from
`~/.claude/skills` with nothing more to do. `grok inspect` shows both, tagged
`[claude]`. Otherwise:

```bash
grok mcp add docist \
  -e DOCIST_API_KEY=your-key-here \
  -e DOCIST_BASE_URL=https://docist-production.up.railway.app \
  -- uvx --from /path/to/docist/integrations/mcp docist-mcp
```

or add this to `~/.grok/config.toml` (or a trusted project's
`.grok/config.toml`), from [`install/grok/config.toml`](install/grok/config.toml):

```toml
# Add to ~/.grok/config.toml (or a trusted project's .grok/config.toml).
[mcp_servers.docist]
command = "uvx"
args = ["--from", "/path/to/docist/integrations/mcp", "docist-mcp"]
env = { DOCIST_API_KEY = "your-key-here", DOCIST_BASE_URL = "https://docist-production.up.railway.app" }
```

`env` values may be `${DOCIST_API_KEY}` to take the key from the shell Grok
runs in. `grok mcp doctor docist` starts the server and lists its tools.

Skill: Grok reads `~/.claude/skills`, `~/.agents/skills` and `~/.grok/skills`;
copy the folder into any one of them.

### Muse Code (Meta)

Muse Code has no `mcp add` command. Add Docist under `mcpServers` in
`~/.config/muse/settings.json` (`$XDG_CONFIG_HOME/muse/settings.json` if
that is set), from [`install/muse-code/settings.json`](install/muse-code/settings.json),
keeping anything already there:

```json
{
  "schema_version": 1,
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

`schema_version: 1` is required; Muse refuses to start without it. A stdio
server gets a cleared environment (`HOME`, `PATH` and a few others), so the key
must be in `env`, literally or as `"${DOCIST_API_KEY}"`. Muse does not read
`~/.claude.json`. It does read a project's `.mcp.json` (below) in a trusted
workspace. Open `/mcp` in Muse to check.

Skill: Muse reads `~/.claude/skills` and `~/.agents/skills`; nothing to copy if
it is already in either.

### Google Antigravity

Not verified. Antigravity's documentation could not be reached from the
environment this integration was prepared in, and its CLI was deliberately not
installed or run, so there is no snippet here rather than a guessed one.
Whether and how it takes a local stdio MCP server, and where it looks for
skills, could not be checked. If your version takes a stdio server with a
command, arguments and environment variables, the values are the same as for
every other agent: command `uvx`, arguments
`--from /path/to/docist/integrations/mcp docist-mcp`, environment
`DOCIST_API_KEY` and `DOCIST_BASE_URL`.

### OpenCode

```bash
opencode mcp add docist --global \
  --env DOCIST_API_KEY=your-key-here \
  --env DOCIST_BASE_URL=https://docist-production.up.railway.app \
  -- uvx --from /path/to/docist/integrations/mcp docist-mcp
```

or add this to `~/.config/opencode/opencode.json` (or a project's
`opencode.json`), from [`install/opencode/opencode.json`](install/opencode/opencode.json):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "docist": {
      "type": "local",
      "command": ["uvx", "--from", "/path/to/docist/integrations/mcp", "docist-mcp"],
      "enabled": true,
      "environment": {
        "DOCIST_API_KEY": "your-key-here",
        "DOCIST_BASE_URL": "https://docist-production.up.railway.app"
      }
    }
  }
}
```

This is the OpenCode 1 shape, which OpenCode 2 also accepts, so one file works
for both. OpenCode 2's own shape nests servers one level deeper, under
`"mcp": {"servers": {...}}`, and drops `enabled`; `opencode mcp add` on
OpenCode 2 writes that form. To take the key from your shell instead of the
file, write `"DOCIST_API_KEY": "{env:DOCIST_API_KEY}"` (OpenCode does not
expand `${...}`). Check with `opencode mcp list`; right after OpenCode starts
its background service the first call can still say "No MCP servers
configured", so run it again.

Skill: OpenCode reads `~/.claude/skills` and `~/.agents/skills`; nothing to
copy if it is already in either.

### GitHub Copilot CLI

```bash
copilot mcp add docist \
  --env DOCIST_API_KEY=your-key-here \
  --env DOCIST_BASE_URL=https://docist-production.up.railway.app \
  -- uvx --from /path/to/docist/integrations/mcp docist-mcp
```

or add this to `~/.copilot/mcp-config.json`, from
[`install/copilot-cli/mcp-config.json`](install/copilot-cli/mcp-config.json):

```json
{
  "mcpServers": {
    "docist": {
      "type": "local",
      "command": "uvx",
      "args": ["--from", "/path/to/docist/integrations/mcp", "docist-mcp"],
      "env": {
        "DOCIST_API_KEY": "your-key-here",
        "DOCIST_BASE_URL": "https://docist-production.up.railway.app"
      },
      "tools": ["*"]
    }
  }
}
```

Copilot passes the server only `PATH` and a few platform variables from your
shell; everything else goes in `env`, where `${DOCIST_API_KEY}` is expanded.
Copilot does not read `~/.claude.json`. Check with `copilot mcp get docist`.

Skill: Copilot does not read `~/.claude/skills` (only a project's
`.claude/skills`). Copy the folder to `~/.copilot/skills/` or
`~/.agents/skills/`, then check with `copilot skill list`:

```bash
mkdir -p ~/.copilot/skills
cp -r /path/to/docist/integrations/skill/docist ~/.copilot/skills/
```

### One project file for several agents

To share the setup with everyone working in a repository, commit a `.mcp.json`
at its root, from [`install/claude-code/mcp.json`](install/claude-code/mcp.json).
Claude Code, Grok Build, Muse Code and Copilot CLI all read it (each only once
you trust the folder); everyone sets `DOCIST_API_KEY` in their own shell, so no
key is committed:

```json
{
  "mcpServers": {
    "docist": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "/path/to/docist/integrations/mcp", "docist-mcp"],
      "env": {
        "DOCIST_API_KEY": "${DOCIST_API_KEY}",
        "DOCIST_BASE_URL": "https://docist-production.up.railway.app"
      }
    }
  }
}
```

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
| "Docist needs an API key" | Set `DOCIST_API_KEY` in the server's config (above) and restart your agent |
| "Docist did not accept the API key" | The key is wrong or was revoked. Create a new one at `/account`, update the config, restart your agent |
| "Daily limit reached ... Operations reset at ... UTC" | You've used today's operations; they reset at midnight UTC. Verify your email for the free-account limit, or wait |
| "rate-limiting requests from this address" | Too many calls in a minute. Wait the number of seconds given |
| "File too large" | Under 50 MB per call (90 MB of PDFs and Word files to merge and convert on paid plans). Merge in batches, or compress big PDFs in Page Tools first |
| "Unsupported file type" | The error lists what that tool accepts. Convert the file first (`docist_convert`), or use a PDF |
| "Can't reach Docist at ..." | Check your connection and `DOCIST_BASE_URL` (no trailing `/api`) |
| "did not answer within N seconds" | Big jobs take time. Retry, send fewer files, or raise `DOCIST_TIMEOUT` |
| "OCR requires Tesseract and Ghostscript" | The Docist server you're using has no Tesseract installed; the Docker image includes it |
| The tools don't show up | Run your agent's list command (`claude mcp list`, `codex mcp list`, `grok mcp doctor docist`, `opencode mcp list`, `copilot mcp get docist`, or `/mcp` in Muse Code), or check Claude Desktop's MCP log (Settings → Developer). Run `uvx --from /path/to/docist/integrations/mcp docist-mcp` in a terminal: it should wait silently for input (Ctrl+C to stop). An error there is the real problem |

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
once over real stdio. `test_harness_install.py` checks the snippets in
`install/`: each parses in its own format (JSON or TOML), starts the same
command with the same variables, uses only fields its agent documents, and
appears in this README exactly as in the file; it also checks the skill
against every agent's naming rules. The MCP server's own dependencies are pinned in
`mcp/pyproject.toml` and are not part of the app's `requirements.txt`.
