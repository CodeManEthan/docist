# Docist manual hand-tests

Checklists for hand-testing every user-facing feature. Automated tests
(more than 1,700 pytest and 300 node tests) cover the logic; these cover
what only a person can judge: the browser UX, real downloads opened in real
viewers, drag and drop, and the error messages users actually see.

## One-time setup per session

```bash
source .venv/bin/activate
python tests/manual/make_fixtures.py     # writes tests/manual/fixtures/ (~20 MB, gitignored)
```

OCR checks (03/P8–P9, 04/E4–E5, 02/C10, 06/A12) need `tesseract` and `gs` on the
host — the UI greys those controls out if they're missing, and you can
skip those items.

**Password for both encrypted fixture PDFs:** `docist-test`

## Server modes

| Mode | Command | Used by |
|---|---|---|
| Default | `DOCIST_LIMIT_ANON=100000 DOCIST_API_ANONYMOUS=1 ./run.sh` → http://localhost:5010 | checklists 01–06 |
| Accounts | `DOCIST_LIMIT_ANON=3 DOCIST_LIMIT_FREE=20 DOCIST_MAX_UPLOAD_MB=5 DOCIST_RATE_LIMIT=10 DOCIST_RATE_WINDOW=60 ./run.sh` | checklist 07 |

The default-mode overrides keep 01–06 about the tools: out of the box an
anonymous visitor gets only 10 operations a day and `/api/v1` POSTs need an
API key, so a full pass would hit the daily limit and 06's keyless curls
would get 401. The accounts-mode overrides make failures reachable by hand:
a 3-operation guest allowance, a 5 MB cap that lets `padding-6mb.pdf`
trigger the oversized-upload path, and 10 POSTs/minute so the rate limiter
fires without 30 rapid submits.

## Checklists (suggested order)

1. `01-merge.md` — Merge & Convert page (13 checks)
2. `02-convert.md` — Convert Files page (12 checks)
3. `03-pages.md` — Page Tools (12 checks)
4. `04-print-export.md` — Print Prep + Export (11 checks)
5. `05-security.md` — Watermark & Security (11 checks)
6. `06-api.md` — REST API via curl, every `/api/v1` endpoint (21 checks)
7. `07-auth-hardening.md` — accounts, daily limits, API keys, owner-bound downloads, CSRF, throttles (16 checks)
8. `08-packet.md` — Packet Builder at /packet: drag, touch, keyboard, screen reader, card states, drafts, sections, contents, page numbers, grid view, folding sections (17 checks)
9. `09-walkthrough.md` — the guided walkthrough: auto-open, steps across pages, end and dismiss, start links, phone width (10 checks)

Roughly 2–2.5 hours for a full pass.

**Smoke subset (~30 min):** items marked ⚡ — one representative check
per feature. Run it after small changes; run everything before a release.

## Tips

- The walkthrough opens by itself on `/` the first time in each browser; press "Don't show again" once and it stays out of the way for the other checklists.
- Results land in `output/` and are pruned after 24 h; re-running the
  same operation on the same file yields a `_1`-suffixed second result.
- Where a checklist quotes an error message, expect that exact text —
  they're lifted from the source.
- Check items off with `[x]` in your editor as you go; `git checkout`
  the files afterwards (or commit a dated copy if you want a record).
