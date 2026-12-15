#!/usr/bin/env node
/*
 * Captures the landing page's hero media from the real Packet Builder:
 * three stills and one looping clip with its two posters (the first frame,
 * and a frame with the files in order for reduced motion), built from the
 * sample files in this folder. See docs/sample-packet/README.md for how to run it.
 *
 *   node docs/sample-packet/capture.js [--base http://127.0.0.1:5011] [--only stills|clip]
 *
 * Needs a running Docist (any port), Playwright with Chromium, and ffmpeg
 * built with libx264, libvpx-vp9 and libwebp. Writes into static/hero/.
 *
 * Nothing in the app is changed. A capture-only stylesheet, injected into
 * the browser, hides what must never be in the pictures: the nav (it holds
 * the daily count), the operations-left line, the upload limits on the
 * empty page and the footer. A drawn pointer shows where each click lands;
 * headless Chromium draws none.
 */
'use strict';

const { chromium } = require('playwright');
const { execFileSync } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const SAMPLES = __dirname;
const OUT = path.join(ROOT, 'static', 'hero');
const args = process.argv.slice(2);
const opt = name => { const i = args.indexOf(name); return i >= 0 ? args[i + 1] : null; };
const BASE = (opt('--base') || 'http://127.0.0.1:5011').replace(/\/$/, '');
const ONLY = opt('--only');

// The frame: 4:3, the hero slot's ratio (.landing-shot in static/landing.css).
const VIEW = { width: 1024, height: 768 };
const SCALE = 2;
const STILL = { width: 1280, height: 960 };
const CLIP = { width: 1024, height: 768, fps: 30 };

// The order the files are added in; the agenda is then moved to the start.
const FILES = ['budget.xlsx', 'meeting-agenda.docx', 'sign-in-sheet.pdf', 'flyer-scan.jpg'];

const CAPTURE_CSS = `
.tool-nav, .site-footer, #pkOps, #pkEmptyOps, .pk-empty .pk-hint,
.pk-empty .where-files-go { display: none !important; }
.pk-wrap { margin-top: 18px !important; }
.pk-aside { top: 12px !important; max-height: calc(100vh - 12px - 100px) !important; }
#heroPointer {
    position: fixed; left: 0; top: 0; width: 22px; height: 22px; z-index: 2147483647;
    pointer-events: none; transform: translate(480px, 760px);
    transition: transform 650ms cubic-bezier(.45, 0, .25, 1), opacity 250ms;
    filter: drop-shadow(0 2px 3px rgba(0,0,0,.55));
}
#heroPointer.press { transition: transform 650ms cubic-bezier(.45, 0, .25, 1), opacity 250ms; }
#heroPointer svg { transition: transform 120ms; transform-origin: 3px 3px; }
#heroPointer.press svg { transform: scale(.84); }
`;
const POINTER = `<svg viewBox="0 0 22 22" width="22" height="22"><path d="M3 2l14 9.5-6.2 1.1 3.6 6.9-2.6 1.3-3.6-6.9L3.6 18z" fill="#fff" stroke="#111" stroke-width="1.3" stroke-linejoin="round"/></svg>`;

function ffmpeg(...a) {
    execFileSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-y', ...a], { stdio: 'inherit' });
}

async function openBuilder(browser, viewport) {
    const page = await browser.newPage({ viewport: viewport || VIEW, deviceScaleFactor: SCALE, acceptDownloads: true });
    // The media show the list: pin it, whatever the default or a stored choice.
    await page.addInitScript(() => {
        try { localStorage.setItem('docist.packet.view', 'list'); } catch (e) { /* storage blocked */ }
    });
    await page.goto(BASE + '/packet');
    await page.addStyleTag({ content: CAPTURE_CSS });
    await page.evaluate(svg => {
        const el = document.createElement('div');
        el.id = 'heroPointer';
        el.innerHTML = svg;
        document.body.appendChild(el);
    }, POINTER);
    await page.waitForLoadState('networkidle');
    return page;
}

// The drawn pointer glides to the middle of `selector`, presses, and the
// real click follows: same place, no jitter.
async function pointTo(page, selector, { press = true, settle = 700 } = {}) {
    const box = await page.locator(selector).first().boundingBox();
    const x = Math.round(box.x + box.width / 2), y = Math.round(box.y + box.height / 2);
    await page.evaluate(([x, y]) => {
        document.getElementById('heroPointer').style.transform = `translate(${x - 3}px, ${y - 3}px)`;
    }, [x, y]);
    await page.waitForTimeout(settle);
    if (press) {
        await page.evaluate(() => document.getElementById('heroPointer').classList.add('press'));
        await page.waitForTimeout(110);
        await page.evaluate(() => document.getElementById('heroPointer').classList.remove('press'));
    }
    return { x, y };
}

async function hidePointer(page) {
    await page.evaluate(() => { document.getElementById('heroPointer').style.opacity = '0'; });
}

async function addFiles(page, viaButton) {
    const chooser = page.waitForEvent('filechooser');
    if (viaButton) await pointTo(page, '#pkEmptyAdd');
    await page.click('#pkEmptyAdd');
    await (await chooser).setFiles(FILES.map(f => path.join(SAMPLES, f)));
}

async function waitReady(page) {
    await page.waitForFunction(() => !document.querySelector('#pkBuild').disabled
        && !document.querySelector('.pk-card img:not([src^="blob:"])'), null, { timeout: 60000 });
}

// The agenda (second card) to the start of the packet, through its menu.
async function moveAgenda(page, show) {
    const card = '.pk-card:has(.pk-name:text-is("meeting-agenda.docx"))';
    if (show) await pointTo(page, card + ' [data-act="menu"]');
    await page.click(card + ' [data-act="menu"]');
    if (show) await page.waitForTimeout(650);
    const item = '#pkMenu :text-is("Move to start")';
    if (show) await pointTo(page, item, { settle: 600 });
    await page.click(item);
}

async function build(page, show) {
    if (show) await pointTo(page, '#pkBuild');
    await page.click('#pkBuild');
    await page.waitForSelector('#pkResult:not([hidden])', { timeout: 120000 });
}

async function quiet(page) {
    // No focus ring left on whatever was last clicked, and the moved card's
    // one-second highlight over.
    await page.evaluate(() => { if (document.activeElement) document.activeElement.blur(); });
    await page.waitForTimeout(1200);
}

// The built packet, as the Download button hands it over.
async function download(page, show) {
    if (show) await pointTo(page, '#pkDownload');
    const [file] = await Promise.all([page.waitForEvent('download'), page.click('#pkDownload')]);
    const dest = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'docist-pdf-')), file.suggestedFilename());
    await file.saveAs(dest);
    return dest;
}

// The packet open in Chromium's PDF viewer at its first numbered page, with
// the bookmarks panel showing.
async function openPdf(page, pdf) {
    await page.goto('file://' + pdf + '#page=2');
    await page.waitForTimeout(1100);
    await page.mouse.click(34, 146);       // the viewer's "Document outline" button
    await page.mouse.move(VIEW.width - 2, VIEW.height - 2);
    await page.waitForTimeout(900);
}

async function shoot(page, name, clip) {
    const png = path.join(os.tmpdir(), `docist-${name}-raw.png`);
    await page.screenshot({ path: png, clip: clip || { x: 0, y: 0, ...VIEW } });
    const scale = `scale=${STILL.width}:${STILL.height}:flags=lanczos`;
    ffmpeg('-i', png, '-vf', scale, '-c:v', 'libwebp', '-quality', '82', '-compression_level', '6',
        path.join(OUT, `${name}.webp`));
    // PNG fallback: 256 colours, which the dark UI takes with no visible banding.
    ffmpeg('-i', png, '-filter_complex',
        `[0]${scale},split[a][b];[a]palettegen=max_colors=256:stats_mode=full[p];[b][p]paletteuse=dither=sierra2_4a`,
        '-pred', 'mixed', path.join(OUT, `${name}.png`));
    fs.unlinkSync(png);
}

async function stills(browser) {
    // 1. The files in order, just before building.
    let page = await openBuilder(browser);
    await hidePointer(page);
    await addFiles(page, false);
    await waitReady(page);
    await moveAgenda(page, false);
    await quiet(page);
    await shoot(page, 'hero-still-1');
    await page.check('#pkOptContents');

    // 2. Built and downloaded: the packet in the browser's PDF viewer, one
    //    bookmark per file and the page number in the corner.
    await build(page, false);
    const pdf = await download(page, false);
    await openPdf(page, pdf);
    await shoot(page, 'hero-still-2');
    await page.close();

    // 3. Tight: the four cards of mixed kinds, each with its page range.
    //    A taller window keeps the build bar below them.
    page = await openBuilder(browser, { width: VIEW.width, height: 1100 });
    await hidePointer(page);
    await addFiles(page, false);
    await waitReady(page);
    await moveAgenda(page, false);
    await quiet(page);
    const list = await page.locator('#pkList .pk-items').boundingBox();
    const x = list.x + 44, w = Math.round(list.width - 44 + 8);
    await shoot(page, 'hero-still-3', { x, y: list.y - 16, width: w, height: Math.round(w * 3 / 4) });
    await page.close();
}

async function clip(browser) {
    const page = await openBuilder(browser);
    const frames = [];
    const cdp = await page.context().newCDPSession(page);
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'docist-clip-'));
    cdp.on('Page.screencastFrame', async f => {
        frames.push({ t: f.metadata.timestamp, wall: Date.now() / 1000, data: f.data });
        try { await cdp.send('Page.screencastFrameAck', { sessionId: f.sessionId }); } catch (e) { /* closed */ }
    });
    await cdp.send('Page.startScreencast', { format: 'png', everyNthFrame: 1 });
    // A ticking element keeps frames coming while nothing on the page moves,
    // so the timeline has no gaps. It is one pixel and transparent.
    await page.evaluate(() => {
        const t = document.createElement('div');
        t.style.cssText = 'position:fixed;left:0;top:0;width:1px;height:1px;opacity:.01;z-index:2147483647;pointer-events:none';
        document.body.appendChild(t);
        let n = 0;
        setInterval(() => { t.style.background = (n++ % 2) ? '#000' : '#010101'; }, 33);
    });

    const start = Date.now();
    await page.waitForTimeout(600);                      // the empty page
    await addFiles(page, true);                          // files appear
    await page.evaluate(() => { document.getElementById('heroPointer').style.transform = 'translate(700px, 420px)'; });
    await waitReady(page);
    await page.waitForTimeout(500);
    await moveAgenda(page, true);                        // reorder
    await page.waitForTimeout(900);
    // The files in order: the frame a visitor who prefers reduced motion
    // sees in place of the empty first frame.
    const orderedAt = Date.now() / 1000;
    await pointTo(page, '#pkOptContents');               // a contents page
    await page.check('#pkOptContents');
    await page.waitForTimeout(700);
    await build(page, true);                             // build
    await page.waitForTimeout(500);
    const pdf = await download(page, true);              // the finished packet
    await openPdf(page, pdf);
    await page.waitForTimeout(1100);
    const stoppedAt = Date.now() / 1000;
    await cdp.send('Page.stopScreencast');
    await page.close();
    console.log(`clip: recorded ${((Date.now() - start) / 1000).toFixed(1)} s, ${frames.length} frames`);

    // Frames arrive only when something changes: give each the time until
    // the next, then resample to a steady frame rate.
    const list = [];
    frames.sort((a, b) => a.t - b.t);
    frames.forEach((f, i) => {
        const file = path.join(dir, `f${String(i).padStart(5, '0')}.png`);
        fs.writeFileSync(file, Buffer.from(f.data, 'base64'));
        // The last frame lasts until the recording stopped: a still page
        // (the PDF viewer at the end) sends no more frames.
        const next = i + 1 < frames.length ? frames[i + 1].t : f.t + (stoppedAt - f.wall);
        list.push(`file '${file}'`, `duration ${Math.max(0.001, next - f.t).toFixed(4)}`);
    });
    list.push(`file '${path.join(dir, `f${String(frames.length - 1).padStart(5, '0')}.png`)}'`);
    fs.writeFileSync(path.join(dir, 'frames.txt'), list.join('\n'));

    const raw = path.join(dir, 'raw.mp4');
    ffmpeg('-f', 'concat', '-safe', '0', '-i', path.join(dir, 'frames.txt'),
        '-vf', `fps=${CLIP.fps},scale=${CLIP.width}:${CLIP.height}:flags=lanczos,format=yuv420p`,
        '-c:v', 'libx264', '-crf', '12', '-preset', 'veryfast', raw);

    // Loop: the last 0.6 s cross-fade into the first frame, so the end
    // lands exactly where the clip starts.
    const dur = parseFloat(execFileSync('ffprobe', ['-v', 'error', '-show_entries', 'format=duration',
        '-of', 'csv=p=0', raw]).toString());
    const fade = 0.6;
    const loop = path.join(dir, 'loop.mp4');
    ffmpeg('-i', raw, '-filter_complex',
        `[0]split[main][head];[head]trim=end_frame=1,loop=loop=${Math.round(fade * CLIP.fps)}:size=1,setpts=N/${CLIP.fps}/TB[first];`
        + `[main]setpts=PTS-STARTPTS[m];[m][first]xfade=transition=fade:duration=${fade}:offset=${(dur - fade).toFixed(3)},format=yuv420p`,
        '-c:v', 'libx264', '-crf', '12', '-preset', 'veryfast', loop);

    const mp4 = path.join(OUT, 'hero-clip.mp4');
    ffmpeg('-i', loop, '-an', '-c:v', 'libx264', '-profile:v', 'high', '-pix_fmt', 'yuv420p',
        '-crf', '24', '-preset', 'slow', '-tune', 'animation', '-movflags', '+faststart', mp4);
    ffmpeg('-i', loop, '-an', '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuv420p', '-b:v', '0', '-crf', '36',
        '-row-mt', '1', '-deadline', 'good', '-cpu-used', '2', path.join(OUT, 'hero-clip.webm'));
    // The poster is the clip's first frame, which is also its last.
    ffmpeg('-i', loop, '-frames:v', '1', '-c:v', 'mjpeg', '-q:v', '4',
        path.join(OUT, 'hero-clip-poster.jpg'));
    // The reduced-motion poster: the frame with the four files in order.
    const stillAt = Math.max(0, orderedAt - frames[0].wall);
    ffmpeg('-ss', stillAt.toFixed(3), '-i', loop, '-frames:v', '1', '-c:v', 'mjpeg', '-q:v', '4',
        path.join(OUT, 'hero-clip-still.jpg'));
    fs.rmSync(dir, { recursive: true, force: true });
}

(async () => {
    fs.mkdirSync(OUT, { recursive: true });
    // The full Chromium build: its PDF viewer shows the finished packet.
    const browser = await chromium.launch({ channel: 'chromium' });
    try {
        if (ONLY !== 'clip') await stills(browser);
        if (ONLY !== 'stills') await clip(browser);
    } finally {
        await browser.close();
    }
    for (const name of fs.readdirSync(OUT).sort()) {
        console.log(`${name.padEnd(26)} ${String(fs.statSync(path.join(OUT, name)).size).padStart(9)} bytes`);
    }
})().catch(e => { console.error(e); process.exit(1); });
