# 09 — Walkthrough

A panel that points at one element of one page at a time: nine steps across
`/`, `/packet`, `/convert`, `/pages`, `/security` and `/api`. It opens by
itself only on `/`, at step 1, until it is ended ("End walkthrough", "Done",
Escape) for this tab or turned off with "Don't show again" for this browser.
"Take the walkthrough" in the intro strip and "Walkthrough" at the foot of
every page start it again at step 1.

Run the server in default mode (see README). W8 also needs the accounts mode,
or any server with a daily guest limit, for the counter.

Use a fresh private window, or clear the site's data first, so no flag is
set. An automated or headless browser never sees the auto-open unless its
localStorage has `docist.walkthrough.allowAutomated` set to `1`.

Check each item at desktop width (about 1440 x 900) and at phone width
(390 x 844, devtools device mode or a phone).

## W1 ⚡ It opens by itself on /
Open http://localhost:5010/.
**Expect:** the panel at the bottom right (a bottom sheet on a phone) with
"1 of 9", "Welcome to Docist", Back greyed out, and a red ring round the
intro strip. Focus stays where it was. A screen reader says the walkthrough
appeared once.
- [ ] Pass

## W2 ⚡ Next through all nine steps
Press Next on each step.
**Expect:** the ring moves to the sample button, then the drop area, then
each step loads its page: `/packet` (the drop area, or the working view
when a draft is restored), `/convert` (the drop area), `/pages` (the
operation radios), `/security` (the Operation dropdown's panel), `/api` (the
first paragraph), then on `/api` the step-9 element (W8). The address bar
never keeps `?walkthrough=`. Focus lands on each step's title. On step 9
Next reads "Done" and closes the panel.
- [ ] Pass

## W3 Back across a page, and wandering off
Start the walkthrough, go to step 4 on `/packet`, press Back.
**Expect:** `/` with step 3. Then press Next to step 2 and click API in the
nav: `/api` shows step 8. Print Prep and Export show nothing; the next tool
page picks the walkthrough up again.
- [ ] Pass

## W4 An ignored auto-open stays on /
In a new tab, let the panel open on `/` and click Convert Files in the nav
without touching the panel.
**Expect:** `/convert` shows nothing. Back on `/`, step 1 opens again.
- [ ] Pass

## W5 ⚡ End, reload, new tab
Press "End walkthrough", then reload `/`.
**Expect:** focus moves to the page heading; nothing opens on reload. Open
`/` in a new tab: step 1 opens there.
- [ ] Pass

## W6 ⚡ Don't show again, then the start links
Press "Don't show again", then open `/` in a new tab.
**Expect:** nothing opens. "Walkthrough" at the foot of the page and "Take
the walkthrough" in the strip both open step 1 (on `/` in place, so queued
files stay). Closing a walkthrough started from the strip button returns
focus to that button.
- [ ] Pass

## W7 Escape, and the Packet Builder
With focus inside the panel, press Escape.
**Expect:** the walkthrough ends. On `/packet` at step 4 with files added,
open a page preview and press Escape: the preview closes and the panel
stays. The panel never covers Build packet, whether the bar sits at the
bottom of the window or higher up on a short page.
- [ ] Pass

## W8 Step 9 by visitor
Reach step 9 as a guest with a daily limit, as a guest on a server with no
limit (`DOCIST_LIMIT_ANON=0`), and signed in.
**Expect:** the ring and the text match: the "N of L left today" counter
for a guest with a limit, Sign in for a guest without one, Account when
signed in. The text ends "To see this again, use Walkthrough at the foot of
any page."
- [ ] Pass

## W9 Phone width
At 390 x 844, and with the phone held sideways, walk all nine steps.
**Expect:** a bottom sheet no taller than about half the screen, its four
buttons in two rows, each easy to tap; the ringed element scrolls into view
above it; no page scrolls sideways.
- [ ] Pass

## W10 No JavaScript, blocked storage, reduced motion
Turn JavaScript off and load `/`; then turn it back on and block site data.
**Expect:** without JavaScript no panel and no "Take the walkthrough"
button, and the footer link just opens `/`. With site data blocked nothing
opens by itself, but both start links still run all nine steps. With
reduced motion on, the page jumps to each target instead of scrolling.
- [ ] Pass
