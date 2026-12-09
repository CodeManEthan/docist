# Sample packet and hero capture

The landing page's hero media (`static/hero/`) is captured from the real
Packet Builder, building a packet from the four invented files here. The
club, street and names are placeholders; nothing refers to a real person,
school or company.

| File | What it is |
| --- | --- |
| `meeting-agenda.docx` | One-page meeting agenda |
| `budget.xlsx` | Budget table, two pages once converted |
| `sign-in-sheet.pdf` | One-page sign-in sheet |
| `flyer-scan.jpg` | A flyer, photographed at a slight angle |
| `make_samples.py` | Writes the four files above |
| `capture.js` | Drives the Packet Builder and writes the stills and the clip |

## Rerun

You need the app's virtualenv, `python-docx` (only for the samples), Node
with Playwright and its Chromium, and ffmpeg with libx264, libvpx-vp9 and
libwebp.

```bash
.venv/bin/pip install python-docx
.venv/bin/python docs/sample-packet/make_samples.py

# A throwaway instance: in-memory database, no daily limit, port 5011.
DATABASE_URL=sqlite:// DOCIST_LIMIT_ANON=0 DOCIST_PORT=5011 .venv/bin/python app.py &

node docs/sample-packet/capture.js                 # stills and clip
node docs/sample-packet/capture.js --only stills   # or one of them
node docs/sample-packet/capture.js --base http://127.0.0.1:5010
```

It writes `static/hero/hero-still-{1,2,3}.{webp,png}`,
`hero-clip.{mp4,webm}`, `hero-clip-poster.jpg` (the clip's first frame, the
empty Packet Builder) and `hero-clip-still.jpg` (the frame with the four files
in order, which visitors who prefer reduced motion see instead), and prints
each file's size. The clip's length depends on how fast the server converts and
builds; on a laptop-class machine it comes out at about 13 seconds.

The script changes nothing in the app. A stylesheet injected into the
browser only hides the nav (it shows the daily count), the operations-left
line, the upload limits on the empty page and the footer, and draws a
pointer where each click lands. The finished packet is shown in Chromium's
own PDF viewer, which is why the script launches the full Chromium build
(`channel: 'chromium'`).

To compare the options in place, run the app with `FLASK_DEBUG=1` and open
`/landing/hero-preview`.
