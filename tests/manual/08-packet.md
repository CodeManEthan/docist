# 08 — Packet Builder

The page is `/packet`. Every page's nav links to it as "Packet Builder",
beside Merge, and the merge page links to it under its heading.

Run the server in default mode (see README), with a short staging TTL so
K9's expiry can be seen without a two-hour wait:

```bash
DOCIST_LIMIT_ANON=100000 DOCIST_API_ANONYMOUS=1 DOCIST_STAGING_TTL_MINUTES=2 ./run.sh
# → http://localhost:5010/packet
```

K11 and K12 use accounts mode instead (README).

```bash
FX=tests/manual/fixtures      # make_fixtures.py writes these
```

Use a mix: two or three PDFs from `$FX` (one with 5+ pages), a `.docx`, a
`.md` and a photo. For the touch checks, open the page from a phone on the
same network (start the server with `DOCIST_HOST=0.0.0.0`) — `crypto.subtle` needs HTTPS or localhost, so on a
phone use a tunnel with HTTPS; on plain HTTP the page says it needs a
secure connection.

## K1 ⚡ Drop, convert, arrange with the mouse
Drop five mixed files on the empty page.
**Expect:** a card per file at once, each "Uploading and converting…" in
turn (one at a time), then its thumbnail, type badge, page count and page
range. Ready cards can be dragged while others still convert. Drag a card by
its header to a new place: an insertion gap shows, the order changes, the
outline's page ranges follow. Expand a card (chevron) and drag a page tile
into another card's pages: that card splits around it, and the tile keeps
its source label ("scan.pdf p2"). A click with a small wobble still opens
the preview rather than dragging.
- [ ] Pass

## K2 ⚡ Preview pop-up
Click a card's name, then a page tile.
**Expect:** a dialog with the page large and "Page 7 of 42 · contract.pdf
p3". Left and Right step through the whole packet across files; Rotate
left/right turn the page (the tile turns too), Delete removes it with an
"Undo" toast, Move to… opens the position dialog. Esc closes and focus goes
back to what opened it. Clicking the expand chevron, the … menu, the ✕ or
the checkbox never opens the preview. A card still converting opens to its
status instead of a page.
- [ ] Pass

## K3 Multi-select and bulk actions
Ctrl/Cmd-click three tiles in two files, then Shift-click a fourth.
**Expect:** the range fills in; the bulk bar shows "N pages selected" with
Rotate left, Rotate right, Delete, Move to position…, Duplicate, Done.
Dragging one selected tile moves them all, in their packet order, with a
count badge on the dragged tile. Ctrl/Cmd-A selects every tile in view, Esc
clears. Rotate, then Delete: the toast offers Undo for about 8 seconds.
- [ ] Pass

## K4 ⚡ Keyboard only, through to the download
Unplug the mouse (or don't touch it). Tab to "Add files", add files, then
arrange using only the keyboard.
**Expect:** every card and tile has a … Move menu (Move to start, Earlier,
Later, Move to end, Move to position…), operated with arrows and Enter. On a
drag handle, Space picks the item up (dashed outline), arrows move it,
Space drops, Esc puts it back. Arrow keys move focus between tiles in the
grid. After every move, focus stays on the moved item, which flashes and
scrolls into view. Ctrl/Cmd-Z undoes, Ctrl/Cmd-Shift-Z or Ctrl-Y redoes.
Tab to Build packet, press Enter, then Download: the PDF opens with the
pages in the arranged order and rotations.
- [ ] Pass

## K5 Screen reader pass
With NVDA (Windows, Firefox or Chrome) and VoiceOver (macOS Safari):
**Expect:** a card reads like "Preview resume.docx, 2 pages, file 1 of 4";
a tile like "Preview page 3 of contract.pdf, packet page 7". Each move is
announced once ("Moved page 3 of contract.pdf to position 5 of 12."). In
grab mode, announcements are prompt and not doubled. Selecting through a
tile's checkbox announces the count. In NVDA browse mode, Space on a tile
does not select it (selection is the checkbox). The preview announces its
position on each step. Status changes ("resume.docx is ready.") are read.
- [ ] Pass

## K6 ⚡ Touch drag from the handle (iOS Safari, Android Chrome)
**Expect:** the page scrolls normally when you swipe over cards. A short
press on a card's or tile's grip (⋮⋮) then drag moves it; a swipe anywhere
else scrolls. The "+" buttons and … menus are visible without hover. Below
640 px wide the layout is one column and expanded pages sit two to a row.
- [ ] Pass on iOS
- [ ] Pass on Android

## K7 Long-press selection mode (iOS Safari, Android Chrome)
Long-press a tile (about half a second, away from its grip).
**Expect:** no iOS image callout; selection mode starts with that tile
selected, checkboxes show and the bulk bar sits at the bottom. A tap now
toggles a tile instead of previewing. "Done", or unticking the last one,
leaves selection mode, and a tap previews again. The preview is full
screen and a sideways swipe steps between pages.
- [ ] Pass on iOS
- [ ] Pass on Android

## K8 Card states
Drop a corrupt PDF, an encrypted PDF, and a file of an unsupported type
(e.g. `.zip`).
**Expect:** each card says why ("Couldn't convert this file: …", "This PDF
needs a password…", "This file type isn't supported.") and offers Remove;
Retry where the file can be sent again. Other cards are unaffected and
Build waits ("1 file not ready yet."). Over your staging limit (more than
100 files, or more than 200 MB, staged at once) the card says how much this packet holds and how much is
held elsewhere, with Remove and Retry.
- [ ] Pass

## K9 Drafts and expiry
Arrange a packet, then reload the tab.
**Expect:** the arrangement returns. Open `/packet` in a new tab: it offers
"Restore your last packet?" and Restore brings the same cards back ready.
Wait past the staging TTL (two minutes with the command above): cards read
"Expired, re-add this file" and keep their places; Re-add with the same
file restores it in place with its page edits; Re-add with a different
file adds a new card after it and says so.
- [ ] Pass

## K10 Paper change
With a `.docx` in the packet, switch Paper from Letter to A4.
**Expect:** before switching, the options panel says how many files will
convert again and how many have page edits that may reset. After, the
`.docx` card converts again ("Converting again for A4…"); PDFs don't.
Undo switches back and the card converts for Letter.

Then, mid-conversion: drop a non-PDF that converts slowly (a long `.docx`
works) and switch the
paper while its card still says "Uploading and converting…".
**Expect:** when that request finishes, the card converts again for the new
paper on its own, then reads ready. It is never left on "Converting again
for …" with nothing in flight, and Build enables once it is ready.
- [ ] Pass

## K11 Operations left and the build refusals
In accounts mode (README), as a guest with 3 operations a day:
**Expect:** the footer shows "N operations left today"; it drops by one per
build, and arranging never uses one. At 0 the empty page says so with
Sign in and sign-up links, and Build is disabled with the reason, while the
arrangement stays. Sign in in another tab, then build here: the page says
"Reload the page. Your arrangement is saved."
- [ ] Pass

## K12 40 files against the rate limit
In accounts mode (10 POSTs a minute), drop 40 small PDFs at once.
**Expect:** the cards fill in one at a time; when the limit answers 429 the
waiting cards say "Waiting…" and carry on by themselves after the
Retry-After, with no card failing. The page stays usable while it works.
- [ ] Pass

## K13 Sections, cover and dividers
Add three files. Press Add section and type "References", then rename the
first section "Resume" in its heading. Use Move to section… on one card,
and on two cards selected together through the bulk bar. From a "+",
add a Cover page (title, subtitle, date, note) and "Add dividers to all
sections". Turn on "Start each section on a right-hand page". Build and
open the PDF.
**Expect:** the cover is page 1 with no number, and a blank follows it so
the Resume divider is on page 3. Each divider shows its section's title,
large and centred, and counts as a page without printing its number. The
PDF's bookmarks are Resume and References, each with its files nested
under it. Section up/down, collapse, delete (its files move to the
neighbouring section, with Undo) and the divider's Edit text form all
work by keyboard, and Escape in a section name puts the old name back.
Deleting a section by keyboard leaves focus on the menu of the section that
took its files. Drag a file from the desktop onto the cover card, onto a
divider card, onto a section heading and into the gap between two sections:
each drop adds a card at the start of that section (the first section for
the cover) and the insertion line shows there first. Type "Łódź" as the
cover title: the form says Ł and ź can't be printed, and the card and the
PDF both show "■ód■".
- [ ] Pass

## K14 Contents page
Add 35 or more files and spread them over three sections. Add a cover,
turn on "Add a contents page" and "Start each section on a right-hand
page", and set "Start numbering at" to 5. Rename one card by keyboard:
its … menu → Rename…, type a new name, Enter.
**Expect:** a Contents page card sits under the cover card, and the outline
lists "Contents (2 pages)" under the cover. Its card opens the pop-up at
"Contents page 1 of 2", marked "numbers are final at build"; each row
shows the section or file name and its first page's number, files indented
under their sections, and the renamed card shows its new name. Clicking a
row goes to that page; → steps to "Contents, continued". × on the card
turns the option off with an Undo toast. Build and open the PDF: the cover
is page 1, a blank page 2, the contents pages 3 and 4 with no number, and
the first section starts on page 5. The contents pages match the pop-up row
for row, and clicking each row in a PDF viewer jumps to the page it names.
The bookmarks still nest files under their sections. Turn the cover and
the right-hand pages off and build again: the contents is page 1 and the
links still land.
- [ ] Pass

## K15 Page numbers on the page images
Add a Letter PDF of three pages, a landscape
PDF, and an A4 PDF whose first page carries its own rotation (it shows
sideways in its file). Insert a blank page after the Letter file and another
after the landscape file, add a cover, add a second section holding a blank
page, turn on "Start each section on a right-hand page", set "Start
numbering at" to 7, and turn the Letter file's second page right once in the
pop-up. Show "All pages".
**Expect:** every file tile, every file and blank card thumbnail, and the
pop-up page show the page's number exactly where the tile caption says
"p. N": the cover, the blank pages added for double-sided printing and
anything before the first section show none. In the pop-up the number is
small, as printed, upright at the bottom of the page as it is shown, the
turned page included. On tiles and thumbnails it is larger (9 px) at the
same spot, and a bottom-right number never runs off the image's right edge.
A blank after the landscape file is landscape, in its card and in the
pop-up, and its number sits by its own shape. Build with each number
position (Bottom right, Bottom center, Bottom left) and open the PDF: on
every page the number sits where the pop-up showed it, with the same label,
upright; bottom center is centred under the page's middle. Turn "Number the
pages" off: every number disappears at once. Change the position, change
the start, and move a page by its handle: the numbers move and relabel at
once, with no wait. Reload: the numbers come back with the draft.
- [ ] Pass

## K16 Grid view
Add 15 PDFs and arrange them into three sections (5, 7 and 3 files), with
a cover and a divider on the third section. Press Grid at the right end of
the toolbar, then reload.
**Expect:** the page opens on the list until Grid is pressed, and on the
grid after the reload (List likewise sticks). The tiles are page sheets in
packet order with no heading rows between sections; a file of two or more
pages has two sheets fanned behind it. Each tile's caption has a dot in its
section's colour, its number and its name, with a line in that colour under
it; each section's first tile (the divider in the third) wears a folder tab
with the section name, its file count, a … menu and a fold arrow (K17), and
the legend over the grid names every section in its colour. Delete two sections: one section
shows no tab, dot or legend, and the caption lines turn grey (Undo twice
to bring the sections back). All pages is
not shown in grid view and is back in the list.
- [ ] Pass

Move the Tile size slider to 110, 180 and 340 on a 1920 px window.
**Expect:** the readout says "9 a row", "6 a row" and "3 a row"; the tiles
resize at once, and at 340 the thumbnails are sharp. Below 160 the type and
page count leave the sub line; below 150 Show pages moves into the tile's …
menu. A reload keeps the size.
- [ ] Pass

From a tab's … menu choose Rename, clear the name and Save; then press Add
section in the toolbar.
**Expect:** the Rename section dialog saves an empty name as "Untitled
section" (Ctrl/Cmd-Z puts the old one back in one step); Cancel and Esc
change nothing. Add section adds a tab at the end and opens the same
dialog with "Section 4" selected. The tab's menu also has Insert at the
start…, which opens the + entries for the section's first place.
- [ ] Pass

Drag tiles with the mouse. Set the slider so a section boundary falls
mid-row (120 on a 1920 px window).
**Expect:**
- Within a section a file goes before or after any of its files.
- Pass over the last file of a section from its left and drop: the file
  stays in that section, at its end, and the placeholder shows in that
  section's colour while you hold it. Pass over the next section's first
  file from its right and drop: the file joins that section at its start
  (placeholder in its colour), and the announcement ends ", in <section>".
- Dropped right after a divider, a file starts that section; dropped just
  before it, it ends the section before.
- Drag the last tile to the top of the grid (on a window short enough that
  the page scrolls, it scrolls up): first place is taken by pointing over
  the first file's tile, or left of it over the cover.
- Drag a section's only file out: an empty tile ("No files yet…") appears
  for its section, and dropping back onto it puts the file back with no
  Undo step. A trailing empty section's tile is reached from either side
  and by pointing past it. Pick a file up and put it down where it was:
  Undo stays as it was and nothing is announced.
- The ghost never goes before the cover or after the "Drop files here or
  Add files" tile.
- Tick three files and drag one: they move together in packet order. Tick
  every file of one section and drag them: that section's empty tile
  shows, and only that section's (a section left with a file shows none).
- Tick the first, third and fifth files of a section, drag the first over
  the third and drop: the three land where the placeholder showed, after
  the second file, and the placeholder kept that section's colour. Tick
  two files in different sections and drag one across the boundary: they
  land in the section whose colour the placeholder showed.
- Drop a file from the desktop at the start of the grid, at a section
  boundary, on the cover, on the end tile and past the last tile: a
  vertical bar shows where it lands first (on the cover, before the first
  section's first file), and the new file lands there.
- [ ] Pass

On a file of two or more pages press Show pages.
**Expect:** a pages panel opens under the tile's row with a notch at the
tile, and its Show pages reads Hide pages. Tick a page: the bulk bar's
Rotate and the page's … menu leave the panel open. Move a page to another
file with its … menu (Later, Move to position…): the panel follows the
page to the file it lands in. Esc with pages ticked closes the panel,
drops its pages from the selection and leaves anything else ticked
selected; focus returns to Show pages. A click outside the panel closes it.
- [ ] Pass

In the list, collapse a section, switch to the grid, tick a file in that
section and a page in a panel, then switch back to the list.
**Expect:** the file in the collapsed section and the page leave the
selection; the rest stays ticked.
- [ ] Pass

Add a corrupt PDF and a `.zip`.
**Expect:** their tiles keep their places with the status text on a
red-edged sheet; Retry, Re-add and Remove, whichever apply, are in the
tile's … menu and, at 160 px and wider, on the sheet too.
- [ ] Pass

Keyboard only: Tab to a tile.
**Expect:** its grip, checkbox, Show pages, … and ✕ show while it has
focus. Left and Right go to the previous and next tile, Up and Down to the
tile above or below, Home and End to the first (the cover) and last tile.
Space on the grip picks the tile up: Left and Right step one place, and at
a section boundary the first step only changes its section ("Moved … to
position 5 of 15, in Supporting documents."); Up and Down move it one row,
and at the top row it goes to the first file's place or says "… is already
in the first row."; Space drops as one undo step, Esc puts it back.
- [ ] Pass

On a phone at 390 px (or a 390 px window).
**Expect:** the page opens on the list; the List / Grid switch and, in the
grid, the slider show. The grid starts at 110 with 3 a row, and each
tile's grip, …, ✕ and + show without hover. A press on the grip then a
drag moves the tile; a long press elsewhere starts selection mode.
- [ ] Pass

Run K1, K3 and K4 again in grid view.
**Expect:** each passes as it does in the list, with tiles for cards and
the pages panel for expanded pages.
- [ ] Pass

## K17 Folding sections in the grid
Start from K16's packet (three sections of 5, 7 and 3 files, a cover, a
divider on the third) in grid view at 180 on a 1920 px window.

Press the arrow at the end of Supporting documents' tab.
**Expect:** the section's seven tiles close up into one folded tile where
they stood: a stack of sheets in the section's colour whose face shows the
first three files' first pages, "+4", "7 files" and "Files 6 to 12", with
the tab still on it and its arrow turned to point right. Under it are a
grip, the section name and "7 files" with the pages they take ("pp. 12
to 25" in a packet like this). The next section's
divider follows it in the same row and file numbers go on from 13. The
announcement says "Collapsed Supporting documents." and focus stays on the
arrow. Its … menu (on hover or focus) is the section menu. It has no
checkbox and no + pill.
- [ ] Pass

Press the folded tile's face; fold it again and Ctrl-click (Cmd-click on a
Mac) the face; fold it again and Shift-click the face; fold it again, Tab
to the face and press Enter.
**Expect:** each opens the section ("Expanded Supporting documents.") and
none ticks anything or starts selection mode; focus lands on the tab's
arrow.
- [ ] Pass

Tick a file in Application and one in Signatures, then press Collapse all
at the right of the legend; then press Expand all.
**Expect:** Collapse all folds all three sections, the ticked files leave
the selection (the bulk bar goes), and Collapse all shows as disabled with
focus still on it; pressing it again does nothing. Expand all opens every
section and is then the disabled one.
- [ ] Pass

Fold Supporting documents and press List; collapse Signatures in the list
and press Grid.
**Expect:** the list shows Supporting documents collapsed; back in the
grid both Supporting documents and Signatures are folded.
- [ ] Pass

Expand all, open Lease's pages panel with Show pages, then fold Supporting
documents.
**Expect:** the panel closes and Lease's pages leave the selection.
- [ ] Pass

Fold Supporting documents. Drag a Signatures file and drop it with the
placeholder just before the folded tile; Undo, and drop one just after it.
**Expect:** before the folded tile the file lands first in Supporting
documents, after it last, and either way the section opens so focus can
follow the file; the placeholder shows Supporting documents' colour.
- [ ] Pass

Drag the folded Supporting documents tile by its face (on a phone, by its
grip).
**Expect:**
- Over a file inside another section the placeholder doesn't move: a
  section only drops between sections.
- Passed over Cover letter from its right, it goes to first place (after
  the cover); passed over Release form from its left, or pointed past it,
  to last place. Each move is one Ctrl/Cmd-Z, and says "Moved section
  Supporting documents to position 1 of 3." (or 3 of 3).
- Dragged into Application and back to where it was, then dropped: nothing
  changes, Undo stays as it was and nothing is announced.
- With Signatures (it has a divider) first and open, passed over its
  divider from its right: first place, before the divider.
- Add section, Cancel the rename, fold the new empty section and move it
  first with the keyboard (below), open it: its "No files yet" tile is
  first. Passed over that tile from its right, or pointed at the cover
  left of it, a folded section goes to first place.
- [ ] Pass

Keyboard only: fold Signatures, Tab to the grip under its folded tile and
press Space.
**Expect:** "Picked up section Signatures…". Left or Up moves it one
section earlier, Right or Down one later ("Moved section Signatures to
position 2 of 3."), Home and End to the first and last place, and at
either end it says "Section Signatures is already first." (or last).
Space drops it as one undo step; Esc puts it back where it was picked up.
- [ ] Pass

Fold Supporting documents in the grid and collapse Signatures in the list,
then reload the tab. Then open the Packet Builder in a new tab and accept
"Restore your last packet?".
**Expect:** after the reload both sections are still folded, in the grid
and in the list; the restored packet in the new tab has the same two
folded. A draft saved before folding existed restores with every section
open.
- [ ] Pass
