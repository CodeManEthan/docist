---
name: docist
description: Use when the person asks to merge or combine files into one PDF or "packet" (with or without a cover page, sections, dividers or a table of contents), convert a document or image to another format, pull out, remove or rotate pages of a PDF, split a PDF, make a PDF smaller, get the text or page images out of a PDF, make a scanned PDF searchable (OCR), lay out a PDF as a booklet or several pages per sheet, or stamp a watermark, header and footer text or Bates numbers on a PDF, and the Docist MCP tools (docist_*) are available. Covers which tool to pick, how to order files for a packet, and what to say when something goes wrong.
---

# Docist document tools

The `docist_*` tools come in two forms with the same names and options:

- **On the person's computer** (tools take `path` / `paths`): they send local
  files to Docist and write the result **next to the first input file**, never
  over an existing file (a clash gets `-2`, `-3`, ... added).
- **Through the Docist connector** (tools take `file_id` / `file_ids`, and
  `docist_list_files` is there): Docist can't see the person's computer or this
  chat, so files go through their Docist **Files** page. See "Files on the
  Docist connector" below.

Every successful call uses one operation from the person's daily Docist
allowance, so don't make calls "just to check", and don't retry a call that
failed for a reason that won't change. `docist_list_files` costs nothing.

## Pick the tool

| The person wants to... | Tool | Notes |
|---|---|---|
| Combine several files into one PDF, a "packet", "bundle", "binder" | `docist_merge` | Any mix of PDF, Word (.docx), Markdown, HTML, text, RTF, CSV, XLSX, images, SVG |
| A packet with a cover page, sections, divider pages or a table of contents, or pages picked and reordered from inside files | `docist_packet` | Same file types as merge. `sections` of `items`; each item a `path` (optional `pages` like `"3,1-2"`, `rotate`, `label`) or `{"blank": true}` |
| Turn one file into another format | `docist_convert` | `target` is an extension: `.pdf`, `.png`, `.md`, `.csv`... |
| Keep only some pages of a PDF | `docist_extract_pages` | `ranges` like `1-3,5` (1-based) |
| Delete some pages of a PDF | `docist_remove_pages` | `ranges` names the pages to drop; one page must remain |
| Turn sideways or upside-down pages | `docist_rotate_pages` | `angle` 90, 180 or 270 clockwise; `ranges` for some pages, empty for all |
| Cut a PDF into several PDFs | `docist_split` | `every_n` with `value: "2"`, or `ranges` with `value: "1-3;4-6"`; returns one .zip |
| Make a PDF smaller, e.g. to email it | `docist_compress` | Recompresses images; lower `image_quality` for smaller files |
| Read or quote what a PDF says | `docist_extract_text` | Then read the .txt it wrote. Set `ocr_fallback` for scans |
| Each page as a picture | `docist_export_images` | `fmt` png or jpg, `dpi` 30-600; returns one .zip |
| Make a scanned PDF searchable/selectable | `docist_ocr` | Adds a text layer; the pages look the same |
| Print a PDF as a folded booklet | `docist_booklet` | Tell them: print double-sided, flip on the short edge, fold |
| Two or four pages per sheet, for handouts | `docist_n_up` | `n` 2 or 4 |
| Stamp DRAFT / CONFIDENTIAL / a name on every page | `docist_watermark` | `position` center (diagonal), header or footer |
| Page numbers, a title or a date in the margins | `docist_header_footer` | Six slots; `{page}` and `{pages}` are filled in, e.g. `"Page {page} of {pages}"` |
| Legal-style page labels (ACME000001...) | `docist_bates_numbers` | `prefix`, `start`, `digits` |

Only PDFs go into every tool but merge and convert. If the person gives a Word
file or image for one of those, convert it to `.pdf` with `docist_convert`
first (one extra operation; say so), then run the tool on the PDF that
conversion wrote.

There is no tool to password-protect or unlock a PDF, because the password
would pass through this chat. Point the person to Watermark & Security on
Docist's site for those, and don't ask for the password.

## Paths

- Always pass **absolute paths**. If the person names files loosely ("the three
  PDFs in Downloads"), list the folder, then confirm the exact files and order
  before merging when there is any doubt.
- Pass only files the person asked about. The tools refuse missing paths,
  folders, unreadable files and the wrong file type before uploading.
- The output lands beside the first input. To put it elsewhere, tell the person
  where it is; don't move or delete their files unless they ask.

## Files on the Docist connector

1. Call `docist_list_files` first. It lists the files in the person's Docist
   account (uploads and earlier results, each with its id, name and expiry) and
   gives the link to their Files page.
2. If a file they mean isn't listed, give them that link and ask them to upload
   it there, signed in to Docist, then call `docist_list_files` again. Never
   paste a file's contents or base64 into a tool call, and don't ask them to.
3. Pass the ids from the list: `file_id` for one file, `file_ids` in order for
   a merge, and `{"file_id": ...}` for each file item of a packet. Two files
   with the same name are fine; the packet keeps each one's own name.
4. Each result is saved as a new file in their Docist account, kept up to 24
   hours. The
   reply gives its `file_id`, so pass that id to the next tool to chain steps
   (convert, then watermark) without a new upload.
5. Give the person the result's `download_url`. It works only for them, signed
   in to Docist. Files and results are kept up to 24 hours; they can delete
   them sooner on the Files page.

Match the person's words to the listed names; when two files could fit, ask
which one before calling.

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
packet of files with no headings is one section with no title. An item's
`pages` are 1-based and kept in the order written, so `"3,1-2"` puts page 3
first. One build is one operation, however many files it has. A refusal names
the item it is about as "section N item M": fix that item, don't retry
unchanged.

Set `output_name` to something meaningful ("rental-application-packet.pdf")
when the person called it a packet or gave it a name. Defaults are fine
otherwise: page numbers on (bottom right), one bookmark per file, Letter paper.
Use `paper: "a4"` for people outside the US/Canada or when asked. Turn on
`blank_pages` only for double-sided printing where each file must start on a
front page. Use `interleave` only for two scans of the fronts and backs of
the same pages.

## After a call

- Report the `output_path` (on the computer) or the `name` and `download_url`
  (on the connector), and the `summary`, in one or two lines. Mention the
  operations left when the summary gives a small number (under 5).
- If the summary carries a `Note:` (for example, a Word file's styling was
  simplified), pass it on in plain words.
- For `docist_extract_text`, read the written .txt file to answer the question;
  don't paste the whole text back unless asked. On the connector, a text up to
  60,000 characters comes back in the reply itself; a longer one is only in the
  result file, which the person can download.

## When something goes wrong

Tool errors are written for the person. Relay them plainly and suggest the fix;
don't retry automatically except where noted.

- **Daily limit reached**: say they've used today's Docist operations and give
  the reset time from the error (it is midnight UTC; convert it to their local
  time if you know their timezone). Don't retry and don't switch to another way
  of doing the job without asking.
- **Rate limited** ("wait N seconds"): wait that long once, then retry once.
- **API key missing or not accepted**: tell them to create a key on the Account
  page of their Docist site (the error names the URL), set it as
  `DOCIST_API_KEY` for the Docist MCP server, and restart it. Never ask them to
  paste the key into the chat, and never print it or write it to a file.
- **File too large**: relay the limit the error gives, and suggest merging in
  smaller batches, or making big PDFs smaller first with `docist_compress`.
- **Unsupported file type**: say which file and what the tool accepts; offer
  `docist_convert` when a conversion would make it work.
- **Can't reach Docist** or **timed out**: the server may be down or the file
  slow to process. Suggest trying again shortly; for a timeout on a big job,
  fewer files per call or a higher `DOCIST_TIMEOUT`.
- **No such file** (connector): the id isn't one of the person's live files;
  it may have expired. Call `docist_list_files` again, and ask
  them to upload it if it's gone. Don't guess ids.
- **Files page full** (connector): the account holds the most files or
  megabytes it can. Ask them to delete files they no longer need on the Files
  page (the error gives the link), or wait for old ones to expire, then try
  again.
- **Another call still running** (connector): Docist runs one call per account
  at a time. Wait a few seconds, then retry once.
- **A message from Docist about the content** (a bad page range, a file that
  isn't really a PDF): relay it and ask for what's needed.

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
