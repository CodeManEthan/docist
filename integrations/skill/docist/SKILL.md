---
name: docist
description: Use when the person asks to merge or combine files into one PDF or "packet" (with or without a cover page, sections, dividers or a table of contents), convert a document or image to another format, pull pages out of a PDF, split a PDF, get the text out of a PDF, make a scanned PDF searchable (OCR), lay out a PDF as a printable booklet, or watermark a PDF, and the Docist MCP tools (docist_*) are available. Covers which tool to pick, how to order files for a packet, and what to say when Docist's daily limit is hit.
---

# Docist document tools

The `docist_*` tools send local files to a Docist server with the person's own
API key and write the result **next to the first input file**, never over an
existing file (a clash gets `-2`, `-3`, ... added). Every successful call uses
one operation from the person's daily Docist allowance, so don't make calls
"just to check", and don't retry a call that failed for a reason that won't change.

## Pick the tool

| The person wants to... | Tool | Notes |
|---|---|---|
| Combine several files into one PDF, a "packet", "bundle", "binder" | `docist_merge` | Any mix of PDF, Word (.docx), Markdown, HTML, text, RTF, CSV, XLSX, images, SVG |
| A packet with a cover page, sections, divider pages or a table of contents, or pages picked and reordered from inside files | `docist_packet` | Same file types as merge. `sections` of `items`; each item a `path` (optional `pages` like `"3,1-2"`, `rotate`, `label`) or `{"blank": true}` |
| Turn one file into another format | `docist_convert` | `target` is an extension: `.pdf`, `.png`, `.md`, `.csv`... |
| Keep only some pages of a PDF | `docist_extract_pages` | `ranges` like `1-3,5` (1-based) |
| Cut a PDF into several PDFs | `docist_split` | `every_n` with `value: "2"`, or `ranges` with `value: "1-3;4-6"`; returns one .zip |
| Read or quote what a PDF says | `docist_extract_text` | Then read the .txt it wrote. Set `ocr_fallback` for scans |
| Make a scanned PDF searchable/selectable | `docist_ocr` | Adds a text layer; the pages look the same |
| Print a PDF as a folded booklet | `docist_booklet` | Tell them: print double-sided, flip on the short edge, fold |
| Stamp DRAFT / CONFIDENTIAL / a name on every page | `docist_watermark` | `position` center (diagonal), header or footer |

Only PDFs go into extract pages, split, extract text, OCR, booklet and watermark.
If the person gives a Word file or image for one of those, convert it to `.pdf`
with `docist_convert` first (one extra operation; say so), then run the tool on
the PDF that conversion wrote.

Docist's API can also rotate, remove pages, compress, do 2-up/4-up, headers and
footers, Bates numbers, page images, and password protect/unlock, but these
tools don't cover those. Point the person to the matching page on their Docist
site (Page Tools, Print Prep, Export, Watermark & Security) instead of
pretending.

## Paths

- Always pass **absolute paths**. If the person names files loosely ("the three
  PDFs in Downloads"), list the folder, then confirm the exact files and order
  before merging when there is any doubt.
- Pass only files the person asked about. The tools refuse missing paths,
  folders and anything over the upload limit (50 MB per call unless the person
  has set a higher `DOCIST_MAX_UPLOAD_MB` for a paid plan) before uploading.
- The output lands beside the first input. To put it elsewhere, tell the person
  where it is; don't move or delete their files unless they ask.

## Ordering files for a packet

`docist_merge` keeps the order of `paths` exactly. Decide the order before calling:

1. If the person gave an order ("cover letter, then resume, then references"),
   use it word for word.
2. Otherwise use the obvious reading order: cover or cover letter first, then
   the main document, then supporting material (appendices, exhibits,
   attachments, receipts, references) and anything named "appendix", "exhibit"
   or "annex" last in their own letter or number order (Exhibit A before B,
   Appendix 2 before 10).
3. Numbered files (`01-intro`, `02-body`) go in number order, not alphabetical
   order (`2` before `10`).
4. If the order is still a guess, say the order you'll use in one line and ask,
   or merge and state the order clearly so it's easy to redo.

When the person asks for a cover, a title page, sections or tabs, divider
pages, or a contents page, use `docist_packet` instead of `docist_merge`, with
the same ordering rules. Put each group of files in its own section with a
short `title`; set `divider: true` when they want a page between sections
(tabs in a binder); set `contents: true` for a table of contents. Give
`cover_title` (and `cover_subtitle`, `cover_date` when known) for a cover. A
packet of files with no headings is one section with no title. One build is
one operation, however many files it has. A refusal names the item it is
about as "section N item M (file)": fix that item, don't retry unchanged.

Set `output_name` to something meaningful ("rental-application-packet.pdf")
when the person called it a packet or gave it a name. Defaults are fine
otherwise: page numbers on (bottom right), one bookmark per file, Letter paper.
Use `paper: "a4"` for people outside the US/Canada or when asked. Turn on
`blank_pages` only for double-sided printing where each file must start on a
front page. Use `interleave` only for two scans of the fronts and backs of
the same pages.

## After a call

- Report the `output_path` and the `summary` in one or two lines. Mention the
  operations left when the summary gives a small number (under 5).
- If the summary carries a `Note:` (for example, a Word file's styling was
  simplified), pass it on in plain words.
- For `docist_extract_text`, read the written .txt file to answer the question;
  don't paste the whole text back unless asked.

## When something goes wrong

Tool errors are written for the person. Relay them plainly and suggest the fix;
don't retry automatically except where noted.

- **Daily limit reached**: say they've used today's Docist operations and give
  the reset time from the error (it is midnight UTC; convert it to their local
  time if you know their timezone). Mention that a verified account, or a paid
  plan, has a higher limit, as the error says. Don't retry and don't switch to
  another way of doing the job without asking.
- **Rate limited** ("wait N seconds"): wait that long once, then retry once.
- **API key missing or not accepted**: tell them to create a key on the Account
  page of their Docist site (the error names the URL), set it as
  `DOCIST_API_KEY` for the Docist MCP server, and restart it. Never ask them to
  paste the key into the chat, and never print it or write it to a file.
- **File too large**: suggest merging in smaller batches, or compressing big
  PDFs first in Page Tools on their Docist site.
- **Unsupported file type**: say which file and what the tool accepts; offer
  `docist_convert` when a conversion would make it work.
- **Can't reach Docist** or **timed out**: the server may be down or the file
  slow to process. Suggest trying again shortly; for a timeout on a big job,
  fewer files per call or a higher `DOCIST_TIMEOUT`.
- **A message from Docist about the content** (bad page range, wrong password,
  a file that isn't really a PDF): relay it and ask for what's needed.

## Examples

"Merge cover.pdf, resume.docx and references.md in my Documents/job folder into
one packet" → `docist_merge` with
`paths: ["/Users/sam/Documents/job/cover.pdf", "/Users/sam/Documents/job/resume.docx", "/Users/sam/Documents/job/references.md"]`,
`output_name: "job-application-packet.pdf"`.

"Make an application packet with a cover, a contents page, my cover letter,
then a Records section with resume.pdf and pages 1 and 3 of transcript.pdf" →
`docist_packet` with `cover_title: "Application"`, `contents: true`,
`sections: [{"title": "Letter", "items": [{"path": ".../cover-letter.docx"}]},
{"title": "Records", "divider": true, "items": [{"path": ".../resume.pdf"},
{"path": ".../transcript.pdf", "pages": "1,3"}]}]`.

"Pages 3 to 7 of contract.pdf as their own file" → `docist_extract_pages` with
`ranges: "3-7"`.

"Make this scan searchable, it's in German" → `docist_ocr` with `language: "deu"`.

"Turn chart.png into a PDF and stamp it DRAFT" → `docist_convert` to `.pdf`, then
`docist_watermark` on the PDF it wrote (two operations).
