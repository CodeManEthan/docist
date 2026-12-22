// ---------------------------------------------------------------------------
// Docist packet builder: the /packet page
//
// Three parts, as in the other static scripts:
//   1. Client functions with no DOM: response classification, the request
//      helpers (each takes the fetch function, so node:test can hand them a
//      fake server), and the stage flow with quota relief.
//   2. DOM wiring: one model state changed only through static/packet-model.js,
//      a full re-render after each change, SortableJS when it loaded and the
//      Move menus always.
//   3. The CommonJS export guard.
//
// One rule holds throughout: a key or click handler acts only when
// its own element is the event's target, and stops the event there.
// ---------------------------------------------------------------------------

/* global Sortable */
const PM = (typeof module !== 'undefined' && module.exports)
    ? require('./packet-model.js')
    : window.PacketModel;

const STAGE_URL = '/packet/stage';
const HOLD_URL = '/packet/hold';
const BUILD_URL = '/packet/build';
const HOLD_RENEW_MS = 5 * 60 * 1000;
const HOLD_MAX_IDS = 500;
const BUSY_RETRIES = 30;
const TOAST_MS = 8000;
const LONG_PRESS_MS = 500;
const LONG_PRESS_SLOP = 8;
const CSRF_MESSAGE = 'Reload the page. Your arrangement is saved.';
const PK_MIB = 1024 * 1024;

// ============================ Client functions ============================

function escapeHtml(str) {
    return String(str).replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
}

function formatMb(bytes) {
    const mb = bytes / PK_MIB;
    if (mb < 0.1) return Math.max(1, Math.round(bytes / 1024)) + ' KB';
    return (mb < 10 ? mb.toFixed(1) : String(Math.round(mb))) + ' MB';
}

function plural(n, one, many) {
    return n + ' ' + (n === 1 ? one : (many || one + 's'));
}

// Retry-After in milliseconds, or the fallback.
function retryAfterMs(value, fallback) {
    const n = parseInt(value, 10);
    return Number.isFinite(n) && n >= 0 ? n * 1000 : fallback;
}

// What a response means for the page (packet-api.json). `body` is the parsed
// JSON or null. Kinds: ok, csrf, expired (any 404 on a staged id), busy (a
// 429 to retry: the lane's `busy` or the POST limit, which has no code),
// daily_limit, quota, full, too_large, bad_items, upload_too_large, rejected,
// error.
function classify(status, body) {
    const b = body || {};
    if (status >= 200 && status < 300) return { kind: 'ok' };
    if (status === 404) return { kind: 'expired' };
    if (status === 429) return { kind: b.code === 'daily_limit' ? 'daily_limit' : 'busy', error: b.error || '' };
    if (status === 413) return { kind: 'upload_too_large', error: b.error || 'This file is over the upload limit.' };
    if (status === 400) {
        if (!b.code && /^Session expired/.test(b.error || '')) return { kind: 'csrf' };
        // A build refusal that names items marks each card (packet-api.json
        // build_refusal); the rest are packet-wide or about one upload.
        if (Array.isArray(b.items) && b.items.length) return { kind: 'bad_items', error: b.error || '', code: b.code };
        const map = { staging_quota: 'quota', staging_full: 'full', too_large: 'too_large' };
        return { kind: map[b.code] || 'rejected', error: b.error || '', code: b.code || '' };
    }
    return { kind: 'error', error: b.error || '' };
}

// The card's text for a build refusal's item code.
const ITEM_CODE_TEXT = {
    expired: 'This file expired. Re-add it, then build again.',
    stale: 'Its page edits no longer fit the file. Re-add it.',
    out_of_range: 'A page of this file is missing. Re-add it.',
    unreadable: "Docist couldn't read this file. Re-add it, or remove it.",
    encrypted: 'This PDF needs a password. Remove the password, then re-add it.',
    invalid: "This item couldn't be used. Remove it and add it again.",
    too_large: 'This file is too large for a packet.',
};

function itemCodeText(code) {
    return ITEM_CODE_TEXT[code] || "This file couldn't be used.";
}

// The card's text for a quota refusal that remains after relief.
function quotaMessage(body) {
    const b = body || {};
    const after = ' Close other Docist tabs or wait a while, then retry.';
    if (b.cap_files && b.subject_files >= b.cap_files) {
        // The file count alone refuses another file, so it is what to name.
        const mineFiles = b.holder_files || 0;
        return 'Over your staging limit of ' + b.cap_files + ' files. This packet holds '
            + plural(mineFiles, 'file') + '. Your other tabs, or other people on your network, hold '
            + plural(Math.max(0, b.subject_files - mineFiles), 'file') + '.' + after;
    }
    const capMb = formatMb(b.cap_bytes || 0);
    const mine = b.holder_bytes || 0;
    const others = Math.max(0, (b.subject_bytes || 0) - mine);
    return 'Over your staging limit of ' + capMb + '. This packet holds ' + formatMb(mine)
        + '. Your other tabs, or other people on your network, hold ' + formatMb(others)
        + '.' + after;
}

async function readJson(response) {
    try {
        return await response.json();
    } catch (e) {
        return null;
    }
}

// POST one file to /packet/stage. Resolves {status, body, retryAfter};
// rejects only when the network fails.
async function stageFile(fetchFn, file, paper, holder) {
    const form = new FormData();
    form.append('file', file, file.name);
    form.append('paper', paper);
    form.append('holder', holder);
    const response = await fetchFn(STAGE_URL, { method: 'POST', body: form });
    return {
        status: response.status,
        body: await readJson(response),
        retryAfter: response.headers.get('Retry-After'),
    };
}

// POST /packet/hold, split so no request carries more than 500 ids. Resolves
// the merged {live, gone}, or null when a request failed.
async function postHold(fetchFn, holder, keep, release) {
    const ids = keep.map(id => ['keep', id]).concat(release.map(id => ['release', id]));
    if (!ids.length) return { live: {}, gone: [] };
    const answer = { live: {}, gone: [] };
    for (let i = 0; i < ids.length; i += HOLD_MAX_IDS) {
        const chunk = ids.slice(i, i + HOLD_MAX_IDS);
        const body = {
            holder,
            keep: chunk.filter(c => c[0] === 'keep').map(c => c[1]),
            release: chunk.filter(c => c[0] === 'release').map(c => c[1]),
        };
        let response;
        try {
            response = await fetchFn(HOLD_URL, {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
            });
        } catch (e) {
            return null;
        }
        const json = await readJson(response);
        if (!response.ok || !json) return null;
        Object.assign(answer.live, json.live || {});
        answer.gone.push(...(json.gone || []));
    }
    return answer;
}

// The binding table's ready rows that the packet names, as /packet/build
// wants them: {hash: stage_id}.
function buildStages(state) {
    const named = PM.packetHashes(state.packet);
    const out = {};
    Object.keys(state.table).forEach(hash => {
        if (named.has(hash) && PM.rowStatus(state.table[hash], state.packet) === 'ready') {
            out[hash] = state.table[hash].stage_id;
        }
    });
    return out;
}

// Can the packet be built now? {ok, reason}. A cover and dividers alone
// are not a packet: the server refuses one with no file or blank page.
function buildReadiness(state, opsLeft) {
    const files = PM.itemOrder(state.packet).filter(e => e.item.kind === 'file');
    const notReady = files.filter(e => PM.rowStatus(state.table[e.item.hash], state.packet) !== 'ready');
    const plan = PM.pagePlan(state.packet, PM.readyCounts(state.table, state.packet));
    const body = plan.pages.some(p => p.kind === 'file' || p.kind === 'blank');
    if (!files.length && !body) return { ok: false, reason: 'Add files to build a packet.' };
    if (notReady.length) {
        return { ok: false, reason: plural(notReady.length, 'file') + ' not ready yet.' };
    }
    if (!body) return { ok: false, reason: 'The packet has no pages.' };
    if (opsLeft === 0) return { ok: false, reason: 'No operations left today. Your arrangement is saved here.' };
    return { ok: true, reason: '' };
}

// The build errors (item id -> code) left once the files with these hashes
// are added again: a re-added file's cards lose the mark a refused build
// put on them, and every other card keeps its own.
function clearBuildErrors(errors, packet, hashes) {
    const again = new Set(hashes);
    const left = new Map(errors);
    PM.itemOrder(packet).forEach(({ item }) => {
        if (item.kind === 'file' && again.has(item.hash)) left.delete(item.id);
    });
    return left;
}

// Is the last build's Download still for the packet on screen? Only while
// the arrangement is the one that was built: a change after the build hides
// it, and an undo back to the built arrangement shows it again.
function resultShown(result, packet) {
    return !!result && result.packet === packet;
}

async function postBuild(fetchFn, state, holder) {
    const response = await fetchFn(BUILD_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ packet: state.packet, stages: buildStages(state), holder }),
    });
    return {
        status: response.status,
        body: await readJson(response),
        remaining: response.headers.get('X-Docist-Usage-Remaining'),
        retryAfter: response.headers.get('Retry-After'),
    };
}

// Stage one file and bind it, with quota relief. `io` gives:
//   fetch, holder, update(fn) to change the page state, get() to read it,
//   release(ids) to POST the releases, toast(text), sleep(ms).
// Resolves the final classification kind ('ok', 'quota', ...).
async function stageWithRelief(io, hash, file) {
    let relieved = false;
    let busy = 0;
    for (;;) {
        io.update(s => Object.assign({}, s, { table: PM.setRow(s.table, hash, { status: 'uploading', reason: '' }) }));
        let res;
        try {
            res = await stageFile(io.fetch, file, io.get().packet.options.paper, io.holder);
        } catch (e) {
            io.update(s => Object.assign({}, s, {
                table: PM.setRow(s.table, hash, { status: 'failed', reason: 'network', message: 'Network lost while uploading.' }),
            }));
            return 'network';
        }
        const c = classify(res.status, res.body);
        if (c.kind === 'ok') {
            const stage = res.body || {};
            if (PM.keyParts(stage.key).hash !== hash) {
                io.update(s => Object.assign({}, s, {
                    table: PM.setRow(s.table, hash, { status: 'failed', reason: 'mismatch', message: 'The server read a different file. Try adding it again.' }),
                }));
                if (stage.stage_id) await io.release([stage.stage_id]);
                return 'mismatch';
            }
            // The tab may have dropped the file while it uploaded.
            if (!PM.namedHashes(io.get()).has(hash)) {
                await io.release([stage.stage_id]);
                return 'ok';
            }
            let result;
            io.update(s => {
                result = PM.bindStage(s, hash, stage);
                return result.state;
            });
            if (result.release.length) await io.release(result.release);
            if (result.reset.length) {
                io.toast(result.reset[0] + ' now has ' + plural(stage.pages, 'page')
                    + ', so its page edits were reset.');
            }
            return 'ok';
        }
        if (c.kind === 'quota' && !relieved) {
            relieved = true;
            let relief;
            io.update(s => {
                relief = PM.releaseUndoOnly(s);
                return relief.state;
            });
            if (relief.release.length) {
                await io.release(relief.release);
                io.toast('Made room by letting go of removed files. Undoing their removal will ask you to re-add them.');
                continue;
            }
        }
        if (c.kind === 'busy' && busy < BUSY_RETRIES) {
            busy++;
            io.update(s => Object.assign({}, s, { table: PM.setRow(s.table, hash, { status: 'waiting', reason: 'busy' }) }));
            await io.sleep(retryAfterMs(res.retryAfter, 2000));
            continue;
        }
        let message;
        if (c.kind === 'quota') message = quotaMessage(res.body);
        else if (c.kind === 'full') message = 'Docist is busy, try again later.';
        else if (c.kind === 'csrf') message = CSRF_MESSAGE;
        else if (c.kind === 'upload_too_large' || c.code === 'encrypted') message = c.error;
        else message = "Couldn't convert this file" + (c.error ? ': ' + c.error : '.');
        io.update(s => Object.assign({}, s, {
            table: PM.setRow(s.table, hash, { status: 'failed', reason: c.kind, message }),
        }));
        return c.kind;
    }
}

// The staging queue: one stage request in flight, matching the server's
// single work lane for staging. `files` maps hash -> File for the files this page still has.
// `hooks`: blocked() is true once the session is lost; done(hash, kind)
// runs after each request.
//
// The paper rule: when a stage request finishes, every row is checked
// against the paper the packet has now, and a row that reads stale is queued
// again while the page has its file. A request carries the paper of the
// moment it was sent, so a paper change while it is open binds the old
// paper; this check is what converts it again. A hash is staged at most once
// per paper, so a server that answers with the wrong paper can't loop.
function createStageQueue(io, files, hooks) {
    const waiting = [];
    const stagedFor = new Map();        // hash -> paper last staged for
    const h = hooks || {};
    let inFlight = false;
    function add(hash) {
        if (!waiting.includes(hash)) waiting.push(hash);
        return next();
    }
    async function next() {
        if (inFlight || (h.blocked && h.blocked())) return;
        const hash = waiting.shift();
        if (!hash) return;
        const file = files.get(hash);
        if (!file || !PM.namedHashes(io.get()).has(hash)) return next();
        inFlight = true;
        stagedFor.set(hash, io.get().packet.options.paper);
        let kind;
        try {
            kind = await stageWithRelief(io, hash, file);
        } finally {
            inFlight = false;
        }
        if (h.done) h.done(hash, kind);
        return restageStale();
    }
    // Queue every row that reads stale under the current paper.
    function restageStale() {
        const paper = io.get().packet.options.paper;
        PM.staleHashes(io.get()).forEach(hash => {
            if (files.has(hash) && stagedFor.get(hash) !== paper && !waiting.includes(hash)) waiting.push(hash);
        });
        return next();
    }
    return {
        enqueue: add,
        restageStale,
        // A hash the user re-added or retried may be staged again.
        forget: hash => { stagedFor.delete(hash); },
    };
}

// What the "+" in a gap of section `sectionId` offers. Dividers are
// offered once sections show as headings (more than one section), since a
// divider shows its section's title; the cover while the packet has none.
function plusEntries(packet, sectionId) {
    const sections = packet.sections || [];
    const showSections = sections.length > 1;
    const section = sections.find(sec => sec.id === sectionId);
    const out = [{ id: 'blank', text: 'Blank page', note: 'Sized like the page before it' }];
    if (showSections && section && !section.divider) {
        out.push({ id: 'divider', text: 'Divider page', note: 'Starts “' + PM.sectionName(section) + '” with its title' });
    }
    if (showSections && sections.some(sec => !sec.divider)) {
        out.push({ id: 'dividers', text: 'Add dividers to all sections' });
    }
    if (!packet.cover) out.push({ id: 'cover', text: 'Cover page', note: 'Title, subtitle and date, first in the packet' });
    out.push({ id: 'files', text: 'Add files here…' });
    return out;
}

// Where a file drop at height `y` lands. `layout` lists
// the sections as drawn, in order: {id, top, bottom, start, count, collapsed,
// cards}. `start` is where the section's items begin (below its heading and
// divider card), `count` is how many items it holds, and `cards` are its
// file cards on screen, {index, top, bottom}. Cover and divider cards are
// never in `cards`: they hold no item, so they can't be a slot.
// The rule: a drop belongs to the first section whose bottom is below the
// pointer. So the toolbar, the cover card, a heading, a divider card and
// the gap after the section before are all that section's start. Inside it,
// the files go before the first card whose middle is below the pointer, or
// at its end. A collapsed section shows no cards, so it takes the drop at
// its start and opens. Below every section is the end of the last one.
// `line` is the height for the insertion line; `open` names a section to
// open. With no section drawn (the empty page), the slot is null: the end.
function dropTarget(y, layout) {
    const sections = layout || [];
    if (!sections.length) return { slot: null, line: null, open: null };
    const sec = sections.find(s => y < s.bottom) || sections[sections.length - 1];
    if (sec.collapsed) return { slot: { section: sec.id, index: 0 }, line: sec.start, open: sec.id };
    const card = sec.cards.find(c => y < (c.top + c.bottom) / 2);
    if (card) return { slot: { section: sec.id, index: card.index }, line: card.top - 12, open: null };
    const last = sec.cards[sec.cards.length - 1];
    return { slot: { section: sec.id, index: sec.count }, line: last ? last.bottom + 10 : sec.start, open: null };
}

// ---- The grid view's pure parts ----

// The view a browser that hasn't picked one opens on.
const DEFAULT_VIEW = 'list';
const VIEW_KEY = 'docist.packet.view';
const TILE_KEY = 'docist.packet.tile';
const TILE = { min: 110, max: 340, step: 10, wide: 180, narrow: 110 };

// The stored view, or the default when nothing valid is stored.
function storedView(raw) {
    return raw === 'list' || raw === 'grid' ? raw : DEFAULT_VIEW;
}

// The stored tile size clamped to the slider's range and rounded to a
// step; with nothing stored, 110 on a narrow window and 180 otherwise.
function tileSize(raw, narrow) {
    const n = raw == null || raw === '' ? NaN : Number(raw);
    if (!Number.isFinite(n)) return narrow ? TILE.narrow : TILE.wide;
    const stepped = TILE.min + Math.round((n - TILE.min) / TILE.step) * TILE.step;
    return Math.max(TILE.min, Math.min(TILE.max, stepped));
}

// The thumbnail width a tile asks for: 160 while the column's rendered
// width in device pixels is 160 or less, else 320 (the thumb endpoint's top).
function gridThumbWidth(columnPx, dpr) {
    return columnPx * (dpr || 1) <= 160 ? 160 : 320;
}

// Columns and their width from a grid's computed grid-template-columns
// ("183.5px 183.5px ..."), or null when it isn't a resolved track list.
function gridTracks(template) {
    const widths = String(template || '').trim().split(/\s+/).map(parseFloat).filter(Number.isFinite);
    return widths.length ? { cols: widths.length, width: widths[0] } : null;
}

// Section colours, in order. Each is light enough on the page (--paper,
// #07070a) for the dot, the underline and the tab band, and `text` is the
// tab's text on it. None is red, so a colour never reads as a state.
const SECTION_COLOURS = [
    { name: 'amber', colour: '#f2b13a', text: '#1c1405' },
    { name: 'cornflower', colour: '#7ea6ff', text: '#0a1226' },
    { name: 'mint', colour: '#5fd3a0', text: '#05190f' },
    { name: 'lavender', colour: '#b79cff', text: '#150c2e' },
    { name: 'lime', colour: '#b5d85a', text: '#141a05' },
    { name: 'sky', colour: '#5cc8e6', text: '#04171d' },
    { name: 'orchid', colour: '#e690d6', text: '#24081e' },
    { name: 'sand', colour: '#cdb894', text: '#1b160c' },
];

// A section's colour, by its id: section sN takes colour (N - 1) mod 8, so
// moving, renaming or deleting a section never recolours another.
function sectionColour(sectionId) {
    const m = /^s(\d+)$/.exec(String(sectionId));
    const n = m ? Math.max(1, Number(m[1])) : 1;
    return SECTION_COLOURS[(n - 1) % SECTION_COLOURS.length];
}

// The grid as drawn is a run of cells in packet order:
//   {kind: 'file', section, index}   a file tile; index counts its section's
//                                    items without the ones being moved
//   {kind: 'folded', section, count} a folded section
//   {kind: 'empty', section}         a section with no drawn file
//   {kind: 'divider', section}       a section's divider page
//   {kind: 'gen'}                    the cover or contents page
//   {kind: 'end'}                    the "Drop files here" tile
// A gap q (0 to cells.length) sits before cells[q]. What a cell offers a
// drop on each side of it, as {slot, open} or null:
function cellOffer(cell, side) {
    if (!cell) return null;
    const at = (index, open) => ({ slot: { section: cell.section, index }, open: open || null });
    switch (cell.kind) {
    case 'file': return at(side === 'after' ? cell.index + 1 : cell.index);
    case 'divider': return side === 'after' ? at(0) : null;
    case 'empty': return at(0);
    case 'folded': return at(side === 'after' ? cell.count : 0, cell.section);
    default: return null;
    }
}

// Where a drop at gap `q` lands. `side` says which cell it was placed
// against: 'after' leans on cells[q - 1], 'before' on cells[q]. The rule:
// the leaned-on cell's offer on its side of the gap wins; when it offers
// nothing, the other cell's offer on its side of the gap is taken; when
// neither offers one, null (only before the first section's divider).
// Returns {slot: {section, index}, open} where open names a folded section
// to open, or null.
function gridSlot(cells, q, side) {
    const before = cells[q - 1];
    const after = cells[q];
    if (side === 'after') return cellOffer(before, 'after') || cellOffer(after, 'before');
    return cellOffer(after, 'before') || cellOffer(before, 'after');
}

// The grid's cells a drag can be placed against: SortableJS's `draggable`.
const GRID_TARGETS = '.pk-gtile, .pk-gdiv, .pk-gempty, .pk-gfold';

// The gap and side gridSlot reads for a placeholder that SortableJS puts
// beside one of the grid's children. `drawn` lists the children in order:
// 'target' for a cell a drag can be placed against (a file, divider, empty
// or folded tile), 'cell' for one it can't (cover, contents, end), and null
// for a child that is not one of the cells (a moved tile, wherever MultiDrag
// leaves it, or a hidden reserve tile). `k` is the child the placeholder
// goes beside and `after` says it goes after it; k = -1 is the grid itself,
// read as after the last target cell. The rule: the gap is the
// placeholder's among the cells drawn without the moved tiles. Beside a
// cell it is the gap on that side of the cell. Beside a moved tile it is
// the gap that tile sits in, leaning the way SortableJS placed it: after
// leans on the cell before the gap, before on the cell after it. Returns
// {q, side}, or null with no target cell to place after.
function gridGap(drawn, k, after) {
    if (k === -1) {
        let n = 0;
        let last = -1;
        drawn.forEach(d => {
            if (!d) return;
            if (d === 'target') last = n;
            n++;
        });
        return last === -1 ? null : { q: last + 1, side: 'after' };
    }
    let q = 0;
    for (let i = 0; i < k; i++) if (drawn[i]) q++;
    if (drawn[k] && after) q++;
    return { q, side: after ? 'after' : 'before' };
}

function isSectionCell(cell) {
    return !!cell && cell.kind !== 'gen' && cell.kind !== 'end';
}

// Cells grouped into the rows they are drawn in, by their boxes' tops.
function gridRows(cells) {
    const rows = [];
    cells.forEach((cell, i) => {
        const row = rows[rows.length - 1];
        if (row && Math.abs(cell.top - row.top) < 1) {
            row.cells.push(i);
            row.bottom = Math.max(row.bottom, cell.bottom);
        } else {
            rows.push({ top: cell.top, bottom: cell.bottom, cells: [i] });
        }
    });
    return rows;
}

// Where a file dropped from the desktop at (x, y) lands. Each cell carries
// its box (left, top, right, bottom). The row is the first whose bottom,
// plus half the gap to the next row, is below y; above every row is the
// first and below every row the last. In that row the cell leaned on is the
// one that spans x, else the nearest by x, and the drop goes before it when
// x is left of its middle, else after it. A cover, contents or end tile
// hands the lean to the nearest section cell. When the slot is null (before
// the first section's divider) the drop takes the gap after that divider,
// so a drop always lands. Returns {slot, open, bar}, bar being {x, top,
// bottom} for a vertical insertion bar half a gap beside the gap used, as
// tall as the row; with no section cell drawn, slot and bar are null.
function gridDropTarget(x, y, cells) {
    const none = { slot: null, open: null, bar: null };
    const list = cells || [];
    const first = list.findIndex(isSectionCell);
    if (first === -1) return none;
    let last = list.length - 1;
    while (!isSectionCell(list[last])) last--;
    const rows = gridRows(list);
    let r = rows.findIndex((row, k) => {
        const next = rows[k + 1];
        const edge = next ? (row.bottom + next.top) / 2 : Infinity;
        return y < edge;
    });
    if (r === -1) r = rows.length - 1;
    const inRow = rows[r].cells;
    let i = inRow.find(k => x >= list[k].left && x < list[k].right);
    if (i == null) {
        const dist = k => (x < list[k].left ? list[k].left - x : x - list[k].right);
        i = inRow.reduce((best, k) => (dist(k) < dist(best) ? k : best), inRow[0]);
    }
    let side = x < (list[i].left + list[i].right) / 2 ? 'before' : 'after';
    if (list[i].kind === 'gen') { i = first; side = 'before'; }
    else if (list[i].kind === 'end') { i = last; side = 'after'; }
    let q = side === 'after' ? i + 1 : i;
    let hit = gridSlot(list, q, side);
    if (!hit) {
        // Before the first section's divider: its start, after the divider.
        side = 'after';
        q = i + 1;
        hit = gridSlot(list, q, side) || { slot: null, open: null };
    }
    const k = side === 'after' ? q - 1 : q;
    const cell = list[k];
    const row = rows.find(rw => rw.cells.includes(k));
    // Half the column gap, read from the first row that has two cells.
    const pair = rows.find(rw => rw.cells.length > 1);
    const half = pair ? Math.max(0, list[pair.cells[1]].left - list[pair.cells[0]].right) / 2 : 13;
    const bar = { x: side === 'after' ? cell.right + half : cell.left - half, top: row.top, bottom: row.bottom };
    return { slot: hit.slot, open: hit.open, bar };
}

// Where a picked-up tile goes one row up (dir < 0) or down (dir > 0).
// `cells` is the grid as drawn with the held tile at `from` (file indexes
// counted with it), `cols` the grid's column count. The target is the cell
// straight above or below, clamped to the first and last section cells;
// the tile goes after it going down and before it going up, so it lands
// straight below or above its old place, by the gridSlot rule over the
// cells without the held tile. Onto the first section's divider going up,
// it takes the slot after the divider. null when it can't move: already in
// the first or last row, or the slot is where the tile already is.
function gridRowDest(cells, from, cols, dir) {
    const held = cells[from];
    if (!held || !(cols >= 1)) return null;
    const first = cells.findIndex(isSectionCell);
    let last = cells.length - 1;
    while (last >= 0 && !isSectionCell(cells[last])) last--;
    if (first === -1) return null;
    const target = Math.max(first, Math.min(last, from + (dir < 0 ? -cols : cols)));
    if (target === from) return null;
    const rest = cells.filter((c, k) => k !== from).map(c => (
        held.kind === 'file' && c.kind === 'file' && c.section === held.section && c.index > held.index
            ? Object.assign({}, c, { index: c.index - 1 }) : c));
    const t = target > from ? target - 1 : target;
    let hit = dir < 0 ? gridSlot(rest, t, 'before') : gridSlot(rest, t + 1, 'after');
    if (!hit && dir < 0) hit = gridSlot(rest, t + 1, 'after');
    if (!hit) return null;
    if (held.kind === 'file' && hit.slot.section === held.section && hit.slot.index === held.index) return null;
    return hit;
}

// Where a dragged folded section lands. `cells` is the grid as drawn
// without its folded tile. The rule: a section drops only at a section
// boundary, a gap whose two sides belong to different sections, the grid's
// start and the cover and contents tiles counting as before every section
// and the end tile as after every section. Its new place is the number of
// sections whose cells come before the gap. null inside a section, between
// the cover and contents, or after the end tile.
function gridSectionDest(cells, q) {
    if (!(q >= 0 && q <= cells.length)) return null;
    const side = cell => (cell.kind === 'gen' ? '<' : cell.kind === 'end' ? '>' : cell.section);
    const left = q > 0 ? side(cells[q - 1]) : '<';
    const right = q < cells.length ? side(cells[q]) : '>';
    if (left === right) return null;
    const before = new Set();
    for (let i = 0; i < q; i++) if (isSectionCell(cells[i])) before.add(cells[i].section);
    return before.size;
}

// The focus key after section `deletedId` of `before` was deleted, giving
// `after` (focus stays with what was acted on). While headings show,
// the section that took its contents keeps focus on its menu. With one
// section left there are no headings, so focus goes to the first item that
// moved; null when none did (the caller focuses the first card).
function sectionDeleteFocus(after, before, deletedId) {
    const i = before.sections.findIndex(s => s.id === deletedId);
    if (i === -1) return null;
    if (after.sections.length > 1) {
        const into = i > 0 ? before.sections[i - 1] : before.sections[1];
        return 's:' + into.id + ':menu';
    }
    const moved = before.sections[i].items[0];
    return moved ? 'c:' + moved.id + ':open' : null;
}

// One deferred action that can be run early. A section rename that lands on
// a blur waits for the click that caused it; Undo and Redo flush it first,
// so they act on the step the user sees. Setting a new
// action runs the one before it.
function createPending() {
    let fn = null;
    const flush = () => {
        if (!fn) return;
        const run = fn;
        fn = null;
        run();
    };
    return {
        set(next) { flush(); fn = next; },
        flush,
    };
}

// The text a card shows for its row (empty when ready).
function statusText(status, row, paper, haveFile) {
    switch (status) {
    case 'waiting': return row && row.reason === 'busy' ? 'Waiting…' : 'Waiting to upload…';
    case 'uploading': return 'Uploading and converting…';
    case 'failed': return (row && row.message) || "Couldn't convert this file.";
    case 'expired': return 'Expired, re-add this file';
    case 'stale': return haveFile ? 'Converting again for ' + (paper === 'a4' ? 'A4' : 'Letter') + '…'
        : 'Re-add to use the new paper size';
    default: return '';
    }
}

// The file name for the result: the cover title, else packet.pdf.
function resultName(packet) {
    const title = packet.cover && packet.cover.title ? packet.cover.title : '';
    const safe = title.replace(/[^\w .-]+/g, '').trim().slice(0, 80);
    return (safe || 'packet') + '.pdf';
}

// ---- Page numbers on the page images ----
// A page's
// number is a layer over its image, placed in PDF points of the page as
// displayed (PM.pageGeometry, PM.numberPlacement) and scaled to the box the
// image is drawn in. The layer sits inside the sheet but undoes the sheet's
// turn and its .77 scale, so it is upright and its pixels are screen pixels.
// Lengths are in cqw, hundredths of the sheet's
// own width, so no layout is measured. The number is an SVG text in a 1 px
// SVG (a 0 px one is not drawn) whose bottom edge is the baseline.
const NUMBER_FLOOR_PX = 9;        // tiles and card thumbnails: never smaller
const SHEET_TURN_SCALE = 0.77;    // sheet(): a quarter-turned sheet shrinks to fit
const DIGIT_EM = 0.556;           // Helvetica's and Arial's digit advance
const PLACEHOLDER_MARK = 'docist\u0000placeholder';   // utils/staging.py PLACEHOLDER_TEXT

// The layer's box and the number's place in it, in hundredths of the sheet
// width. `geo` is a PM.pageGeometry entry; `sheetRatio` the sheet's height
// over its width. The image (geo.image, or the page itself for a drawn
// page) is contained in the sheet, then turned by the user's turn.
function numberBox(geo, position, sheetRatio) {
    const image = geo.image || [geo.w, geo.h];
    const aspect = image[0] / image[1];
    let bw = 100;
    let bh = 100 / aspect;
    if (bh > 100 * sheetRatio) {
        bh = 100 * sheetRatio;
        bw = bh * aspect;
    }
    const turn = geo.turn || 0;
    const quarter = turn % 180 !== 0;
    const scale = quarter ? SHEET_TURN_SCALE : 1;
    const [width, height] = quarter ? [bh * scale, bw * scale] : [bw, bh];
    const at = PM.numberPlacement(position, geo.w);
    return {
        width, height, turn, scale, align: at.align,
        x: at.x * width / geo.w,
        baseline: at.y * height / geo.h,
        size: PM.NUMBER_SIZE * width / geo.w,
    };
}

// The number layer's HTML, or '' when the page shows no number. `small` is
// a tile or a card thumbnail: the number is at least 9 px there, and a
// left-aligned number that would pass the image's right edge is moved left
// to end inside it; the pop-up draws it to scale.
function numberLayer(geo, label, position, sheetRatio, small) {
    if (!geo || label == null) return '';
    const b = numberBox(geo, position, sheetRatio);
    const n = v => String(+v.toFixed(4));
    const cq = v => n(v) + 'cqw';
    const text = String(label);
    const turn = b.turn ? ' rotate(' + (-b.turn) + 'deg)' + (b.scale !== 1 ? ' scale(' + n(1 / b.scale) + ')' : '') : '';
    const size = small ? 'max(' + NUMBER_FLOOR_PX + 'px, ' + cq(b.size) + ')' : cq(b.size);
    let left = cq(b.x);
    if (small && b.align === 'left') {
        left = 'min(' + left + ', calc(' + cq(b.width) + ' - ' + n(text.length * DIGIT_EM) + 'em - 1px))';
    }
    return '<span class="pk-num" aria-hidden="true" style="width:' + cq(b.width) + ';height:' + cq(b.height)
        + ';transform:translate(-50%,-50%)' + turn + '">'
        + '<svg class="pk-num-at" width="1" height="1" focusable="false" style="left:' + left + ';bottom:' + cq(b.baseline)
        + ';font-size:' + size + '"><text y="1"' + (b.align === 'center' ? ' text-anchor="middle"' : '') + '>'
        + escapeHtml(text) + '</text></svg></span>';
}

// Is this the server's "too large to preview" tile? It carries a PNG text
// chunk before its image data; its shape is not the page's, so a page shown
// by it gets no number. `bytes` is the image's start.
function isPlaceholderPng(bytes) {
    const want = Array.from(PLACEHOLDER_MARK, c => c.charCodeAt(0));
    for (let i = 0; i + want.length <= bytes.length; i++) {
        let k = 0;
        while (k < want.length && bytes[i + k] === want[k]) k++;
        if (k === want.length) return true;
    }
    return false;
}

// ============================ Browser wiring ==============================

function initPacket() {
    const $ = sel => document.querySelector(sel);
    const app = $('#pkApp');
    if (!app) return;
    const reduceMotion = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
    const coarse = window.matchMedia && matchMedia('(pointer: coarse)').matches;

    const cfg = {
        opsLeft: app.dataset.opsLeft === undefined ? null : parseInt(app.dataset.opsLeft, 10),
        signedIn: app.dataset.signedIn === '1',
        fileLimitMb: app.dataset.fileLimitMb,
        packetLimitMb: app.dataset.packetLimitMb,
        ttlMinutes: parseInt(app.dataset.ttlMinutes, 10) || 120,
        maxHours: parseInt(app.dataset.maxHours, 10) || 24,
    };

    // ---- Storage, guarded: private windows and blocked site data throw ----
    const store = (() => { try { return window.localStorage; } catch (e) { return null; } })();
    const session = (() => { try { return window.sessionStorage; } catch (e) { return null; } })();
    const tabId = (() => {
        let id = null;
        try { id = session && session.getItem('packet-tab'); } catch (e) { id = null; }
        if (!PM.isTabId(id)) {
            id = PM.makeTabId(crypto.getRandomValues(new Uint8Array(22)));
            try { if (session) session.setItem('packet-tab', id); } catch (e) { /* tab id lives for this load only */ }
        }
        return id;
    })();
    const initialPaper = (() => {
        try { return store && store.getItem('docist.paper') === 'a4' ? 'a4' : 'letter'; } catch (e) { return 'letter'; }
    })();

    // The grid view's two browser settings. The narrow-window rule for the
    // grid (tighter gaps, a smaller starting size) keys on this one query.
    const narrowMq = window.matchMedia ? matchMedia('(max-width: 640px)') : null;
    const readStore = key => { try { return store ? store.getItem(key) : null; } catch (e) { return null; } };
    const writeStore = (key, value) => { try { if (store) store.setItem(key, value); } catch (e) { /* kept for this page load */ } };

    // ---- State ----
    let S = PM.emptyState(initialPaper);
    const files = new Map();            // hash -> File, while this page has it
    let sessionLost = false;
    let accepted = null;                // extensions from /formats
    const ui = {
        expanded: new Set(),
        collapsed: new Set(),           // section ids shown as headings only
        allPages: false,
        sel: new Set(),                 // 'c:<item>' or 'p:<item>:<index>'
        anchor: null,
        selecting: false,               // touch selection mode
        grab: null,                     // {key, snapshot}
        preview: null,                  // {pos, item, openerKey, openerItem, openerIndex, order}
        buildErrors: new Map(),         // item id -> code from a refused build
        building: false,
        result: null,
        focusKey: null,
        flashKey: null,
        insertAt: null,                 // slot for files chosen from a "+" menu
        reAdd: null,                    // item id whose Re-add button opened the picker
        view: storedView(readStore(VIEW_KEY)),          // 'list' or 'grid'
        tile: tileSize(readStore(TILE_KEY), !!(narrowMq && narrowMq.matches)),
        thumbW: 160,                    // the grid's thumbnail width (gridThumbWidth)
        panel: null,                    // item id whose pages the grid's panel shows
    };

    // ---- Live regions and toast ----
    const live = $('#pkLive');
    const liveA = $('#pkLiveAssertive');
    let assertTimer = null;
    function say(text, assertive) {
        if (assertive) {
            clearTimeout(assertTimer);
            assertTimer = setTimeout(() => { liveA.textContent = text; }, 100);
            return;
        }
        live.textContent = '';
        setTimeout(() => { live.textContent = text; }, 30);
    }
    const toast = $('#pkToast');
    let toastTimer = null;
    function showToast(text, withUndo) {
        $('#pkToastText').textContent = text;
        $('#pkToastUndo').hidden = !withUndo;
        toast.hidden = false;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => { toast.hidden = true; }, TOAST_MS);
        say(text);
    }
    $('#pkToastUndo').addEventListener('click', () => { toast.hidden = true; doUndo(); });

    // ---- Changes ----
    // Every arrangement change goes through change(): one undo step, then
    // holds released for hashes nothing names, a draft save and a render.
    function change(packet, message) {
        if (packet === S.packet) return false;
        S = PM.commit(S, packet);
        afterChange();
        if (message) say(message);
        return true;
    }
    function afterChange() {
        const r = PM.releaseUnnamed(S);
        S = r.state;
        r.hashes.forEach(h => { files.delete(h); stager.forget(h); });
        if (r.release.length) releaseStages(r.release);
        ui.buildErrors.clear();
        pruneSelection();
        scheduleDraft();
        render();
        stager.restageStale();
    }
    function update(fn) {
        S = fn(S);
        scheduleDraft();
        render();
    }
    // An update that may turn rows expired (a hold answer, a render's 404):
    // the cards change, so say which.
    function updateExpiring(fn) {
        const before = S.table;
        update(fn);
        const named = PM.packetHashes(S.packet);
        const names = Object.keys(S.table).filter(h => named.has(h) && S.table[h].status === 'expired'
            && (!before[h] || before[h].status !== 'expired')).map(h => S.table[h].name || 'A file');
        if (names.length === 1) say(names[0] + ' expired. Re-add it to use it.');
        else if (names.length) say(plural(names.length, 'file') + ' expired. Re-add them to use them.');
    }
    const pendingRename = createPending();
    function doUndo() {
        pendingRename.flush();
        if (ui.grab || !S.past.length) return;
        S = PM.undo(S);
        ui.sel.clear();
        afterChange();
        say('Undone.');
    }
    function doRedo() {
        pendingRename.flush();
        if (ui.grab || !S.future.length) return;
        S = PM.redo(S);
        ui.sel.clear();
        afterChange();
        say('Redone.');
    }

    // ---- Server holds ----
    function releaseStages(ids) {
        if (ids.length) postHold(fetch, tabId, [], ids);
    }
    async function renewHolds() {
        const keep = PM.keepIds(S);
        if (!keep.length) return;
        const answer = await postHold(fetch, tabId, keep, []);
        if (answer && answer.gone.length) updateExpiring(s => PM.applyHold(s, answer));
    }
    let lastRenew = Date.now();
    setInterval(() => {
        if (document.visibilityState === 'visible') { lastRenew = Date.now(); renewHolds(); }
    }, HOLD_RENEW_MS);
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && Date.now() - lastRenew > HOLD_RENEW_MS) {
            lastRenew = Date.now();
            renewHolds();
        }
    });

    // ---- Drafts ----
    let draftTimer = null;
    function scheduleDraft() {
        clearTimeout(draftTimer);
        draftTimer = setTimeout(() => {
            if (store) PM.saveDraft(store, tabId, S.packet, S.table, Date.now(), Array.from(ui.collapsed));
        }, 300);
    }
    // Folded (collapsed) sections are saved with the draft, so every change
    // to them schedules a save. openSection returns whether it opened one.
    function openSection(sectionId) {
        if (!ui.collapsed.delete(sectionId)) return false;
        scheduleDraft();
        return true;
    }
    async function restoreFrom(draft) {
        const r = PM.restoreDraft(draft);
        S = r.state;
        ui.collapsed.clear();
        r.folded.forEach(id => ui.collapsed.add(id));
        render();
        if (r.keep.length || r.release.length) {
            const answer = await postHold(fetch, tabId, r.keep, r.release);
            if (answer) updateExpiring(s => PM.applyHold(s, answer));
        }
        scheduleDraft();
    }
    function hasItems(draft) {
        return draft && PM.itemOrder(draft.packet).length > 0;
    }

    // ---- Staging queue: one request in flight (the server's work lane) ----
    const io = {
        fetch: (...args) => fetch(...args),
        holder: tabId,
        get: () => S,
        update: fn => update(fn),
        release: async ids => { await postHold(fetch, tabId, [], ids); },
        toast: text => showToast(text, false),
        sleep: ms => new Promise(resolve => setTimeout(resolve, ms)),
    };
    const stager = createStageQueue(io, files, {
        blocked: () => sessionLost,
        done(hash, kind) {
            if (kind === 'csrf') loseSession();
            const row = S.table[hash];
            if (kind === 'ok' && row && row.status === 'ready') say(row.name + ' is ready.');
            else if (row && row.status === 'failed') say((row.name || 'A file') + ': ' + row.message);
        },
    });
    const enqueue = hash => stager.enqueue(hash);
    function loseSession() {
        sessionLost = true;
        const box = $('#pkSession');
        box.textContent = CSRF_MESSAGE;
        box.hidden = false;
    }

    // ---- Adding files ----
    function extOf(name) {
        const i = name.lastIndexOf('.');
        return i === -1 ? '' : name.slice(i).toLowerCase();
    }
    async function addFileList(list, slot, reAddItem) {
        const chosen = Array.from(list || []);
        if (!chosen.length) return;
        if (!(window.crypto && crypto.subtle)) {
            showToast('This page needs a secure connection (HTTPS) to read files.', false);
            return;
        }
        say('Reading ' + plural(chosen.length, 'file') + '…');
        const hashed = [];
        for (const file of chosen) {
            hashed.push({ file, hash: await PM.sha256Hex(await file.arrayBuffer(), crypto.subtle) });
        }
        let packet = S.packet;
        let table = S.table;
        const added = [];
        let restored = 0;
        let slotAt = slot;
        if (reAddItem) {
            const found = PM.findItem(packet, reAddItem);
            if (found) slotAt = { section: found.section.id, index: found.i + 1 };
        }
        hashed.forEach(({ file, hash }) => {
            const row = table[hash];
            files.set(hash, file);
            if (row) {
                // Bytes this tab already knows. An expired,
                // failed or stale row binds again by hash, so every card of
                // this file comes back. A plain drop also adds a card here,
                // unless one of this file's cards is expired and is the one
                // coming back; Re-add never adds a card for the same file.
                const status = PM.rowStatus(row, packet);
                const inPacket = PM.packetHashes(packet).has(hash);
                if (status === 'expired' || status === 'failed' || status === 'stale') {
                    table = PM.setRow(table, hash, { status: 'waiting', reason: '', message: '' });
                    stager.forget(hash);
                    restored++;
                    if (!inPacket && !reAddItem) added.push({ hash, label: file.name });
                } else if (!reAddItem) {
                    added.push({ hash, label: file.name });
                }
                return;
            }
            added.push({ hash, label: file.name });
            const ok = !accepted || accepted.includes(extOf(file.name));
            table = PM.setRow(table, hash, ok
                ? { stage_id: null, key: '', pages: null, bytes: file.size, name: file.name, type: PM.fileType(file.name), status: 'waiting', reason: '', message: '' }
                : { stage_id: null, key: '', pages: null, bytes: file.size, name: file.name, type: PM.fileType(file.name), status: 'failed', reason: 'type', message: "This file type isn't supported." });
        });
        S = Object.assign({}, S, { table });
        ui.buildErrors = clearBuildErrors(ui.buildErrors, S.packet, hashed.map(h => h.hash));
        if (added.length) {
            const before = S.packet;
            const next = PM.addFiles(S.packet, added, slotAt);
            const ids = PM.newItemIds(before, next);
            change(next, plural(added.length, 'file') + ' added.');
            if (ids.length) ui.focusKey = 'c:' + ids[0] + ':open';
            if (reAddItem && added.some(a => !PM.packetHashes(before).has(a.hash))) {
                showToast('That is a different file from the one this card had, so it was added after it.', false);
            }
        } else {
            scheduleDraft();
        }
        if (restored) say(plural(restored, 'file') + ' re-added.');
        render();
        hashed.forEach(({ hash }) => {
            const row = S.table[hash];
            if (row && row.status === 'waiting') enqueue(hash);
        });
    }

    const fileInput = $('#pkFileInput');
    function pickFiles(slot, reAddItem) {
        ui.insertAt = slot || null;
        ui.reAdd = reAddItem || null;
        fileInput.click();
    }
    fileInput.addEventListener('change', () => {
        const slot = ui.insertAt;
        const reAdd = ui.reAdd;
        ui.insertAt = null;
        ui.reAdd = null;
        addFileList(fileInput.files, slot, reAdd).finally(() => { fileInput.value = ''; });
    });
    $('#pkAddFiles').addEventListener('click', () => pickFiles(null));
    $('#pkEmptyAdd').addEventListener('click', () => pickFiles(null));

    // Native file drops on the workspace, with an insertion line. Sortable
    // runs with forceFallback, so the two never collide.
    const main = $('#pkMain');
    const dropline = $('#pkDropline');
    const hasFiles = e => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
    // The drawn sections for dropTarget: only a section's own file cards
    // (`.pk-items > .pk-card` with an item the packet has) are slots.
    function dropLayout() {
        if ($('#pkWork').hidden) return [];
        const out = [];
        $('#pkList').querySelectorAll(':scope > .pk-section').forEach(el => {
            const found = PM.findSection(S.packet, el.dataset.section);
            if (!found) return;
            const r = el.getBoundingClientRect();
            const items = el.querySelector(':scope > .pk-items');
            const head = el.querySelector(':scope > .pk-sec-head');
            const cards = [];
            if (items) {
                Array.from(items.children).forEach(card => {
                    const item = card.classList.contains('pk-card') ? PM.findItem(S.packet, card.dataset.item) : null;
                    if (!item || item.section !== found.section) return;
                    const cr = card.getBoundingClientRect();
                    cards.push({ index: item.i, top: cr.top, bottom: cr.bottom });
                });
            }
            const start = items ? items.getBoundingClientRect().top : (head ? head.getBoundingClientRect().bottom : r.top);
            out.push({ id: found.section.id, top: r.top, bottom: r.bottom, start, count: found.section.items.length, collapsed: !items, cards });
        });
        return out;
    }
    // In grid view a desktop drop reads both coordinates against the
    // tiles' boxes, and the line is a vertical bar beside the gap.
    function gridDrop(e) {
        return $('#pkWork').hidden || !$('#pkGrid') ? null : gridDropTarget(e.clientX, e.clientY, gridCells(null, true).cells);
    }
    document.addEventListener('dragover', e => {
        if (!hasFiles(e)) return;
        e.preventDefault();
        main.classList.add('pk-dragover');
        const mr = main.getBoundingClientRect();
        const hit = ui.view === 'grid' ? gridDrop(e) : null;
        dropline.classList.toggle('pk-dropline-v', !!(hit && hit.bar));
        if (hit && hit.bar) {
            dropline.style.top = (hit.bar.top - mr.top) + 'px';
            dropline.style.left = (hit.bar.x - mr.left) + 'px';
            dropline.style.height = (hit.bar.bottom - hit.bar.top) + 'px';
        } else {
            const { line } = dropTarget(e.clientY, dropLayout());
            const top = line == null ? $('#pkList').getBoundingClientRect().top : line;
            dropline.style.top = (top - mr.top) + 'px';
            dropline.style.left = '';
            dropline.style.height = '';
        }
        dropline.hidden = false;
    });
    document.addEventListener('dragleave', e => {
        if (!e.relatedTarget) { dropline.hidden = true; main.classList.remove('pk-dragover'); }
    });
    document.addEventListener('drop', e => {
        if (!hasFiles(e)) return;
        e.preventDefault();
        dropline.hidden = true;
        main.classList.remove('pk-dragover');
        const hit = ui.view === 'grid' ? gridDrop(e) : null;
        const { slot, open } = hit || dropTarget(e.clientY, dropLayout());
        if (open) openSection(open);
        addFileList(e.dataTransfer.files, slot);
    });

    // ---- Thumbnails: lazy, one render request in flight, retry on busy ----
    const thumbUrls = new Map();        // url -> object URL
    const thumbPlaceholders = new Set(); // urls answered with the too-large tile
    const thumbSizes = new Map();       // url -> [width, height] once an image loaded
    document.addEventListener('load', e => {
        const img = e.target;
        if (img.tagName === 'IMG' && img.dataset.src && img.naturalWidth) {
            thumbSizes.set(img.dataset.src, [img.naturalWidth, img.naturalHeight]);
        }
    }, true);
    const thumbQueue = [];
    let thumbBusy = false;
    const observer = 'IntersectionObserver' in window ? new IntersectionObserver(entries => {
        entries.forEach(entry => {
            if (!entry.isIntersecting) return;
            observer.unobserve(entry.target);
            wantThumb(entry.target.dataset.src, false);
        });
    }, { rootMargin: '200px' }) : null;
    function wantThumb(url, urgent) {
        if (!url || thumbUrls.has(url)) return;
        const i = thumbQueue.indexOf(url);
        if (i !== -1) thumbQueue.splice(i, 1);
        if (urgent) thumbQueue.unshift(url); else thumbQueue.push(url);
        pumpThumbs();
    }
    async function pumpThumbs() {
        if (thumbBusy) return;
        const url = thumbQueue.shift();
        if (!url) return;
        thumbBusy = true;
        let wait = 0;
        try {
            const response = await fetch(url);
            const c = classify(response.status, null);
            if (c.kind === 'ok') {
                const blob = await response.blob();
                if (isPlaceholderPng(new Uint8Array(await blob.slice(0, 256).arrayBuffer()))) thumbPlaceholders.add(url);
                thumbUrls.set(url, URL.createObjectURL(blob));
                document.querySelectorAll('img[data-src="' + url + '"]').forEach(img => showImage(img, url));
            } else if (c.kind === 'expired') {
                const sid = url.split('/')[3];
                updateExpiring(s => PM.expireStages(s, [sid]));
            } else if (c.kind === 'busy') {
                thumbQueue.unshift(url);
                wait = retryAfterMs(response.headers.get('Retry-After'), 2000);
            }
        } catch (e) {
            // Network trouble: leave the placeholder; scrolling asks again.
        }
        setTimeout(() => { thumbBusy = false; pumpThumbs(); }, wait);
    }
    function thumbUrl(row, src, w) {
        return '/packet/stage/' + encodeURIComponent(row.stage_id) + '/' + (w > 320 ? 'page' : 'thumb') + '/' + src + '?w=' + w;
    }
    // Show a loaded render; the too-large tile is marked, so the page's
    // number layer hides over it (packet.css).
    function showImage(img, url) {
        img.src = thumbUrls.get(url);
        img.classList.toggle('pk-ph', thumbPlaceholders.has(url));
    }
    function loadImages(root) {
        root.querySelectorAll('img[data-src]').forEach(img => {
            const url = img.dataset.src;
            if (thumbUrls.has(url)) showImage(img, url);
            else if (observer) observer.observe(img);
            else wantThumb(url, false);
        });
    }

    // ---- Rendering ----
    const list = $('#pkList');
    function counts() {
        return PM.readyCounts(S.table, S.packet);
    }
    function rowOf(item) {
        return item.kind === 'file' ? S.table[item.hash] : null;
    }
    function statusOf(item) {
        return item.kind === 'file' ? PM.rowStatus(S.table[item.hash], S.packet) : 'ready';
    }
    function pageName(item, ref) {
        return item.label + ' p' + (ref.src + 1);
    }
    function rangeText(info) {
        if (!info || info.label == null) return '';
        const last = info.label + (info.last - info.first);
        return info.first === info.last ? 'p. ' + info.label : 'pp. ' + info.label + '–' + last;
    }
    // A page sheet: paper of the packet's shape, the image contained in it,
    // turned by the user's rotation. `num` is the page's number layer
    // (numberHtml). `shape` gives a drawn blank or pad sheet its own size
    // ([w, h] in points), which its number is placed against.
    function sheet(rot, img, extraClass, num, shape) {
        const style = (rot ? 'transform:rotate(' + rot + 'deg)' + (rot % 180 ? ' scale(' + SHEET_TURN_SCALE + ')' : '') + ';' : '')
            + (shape ? 'aspect-ratio:' + shape[0] + ' / ' + shape[1] + ';--ar:' + shape[0] + ' / ' + shape[1] + ';' : '');
        return '<span class="pk-sheet ' + (extraClass || '') + ' pk-' + S.packet.options.paper + '"' + (style ? ' style="' + style + '"' : '') + '>'
            + (img || '') + (num || '') + '</span>';
    }
    function imgTag(row, src, w, alt) {
        const url = thumbUrl(row, src, w);
        return '<img alt="' + escapeHtml(alt) + '" data-src="' + escapeHtml(url) + '"'
            + (thumbUrls.has(url) ? ' src="' + thumbUrls.get(url) + '"' + (thumbPlaceholders.has(url) ? ' class="pk-ph"' : '') : '')
            + ' draggable="false">';
    }
    // Page numbers for one render: each planned page's displayed size
    // and the number it shows (PM.pageGeometry, PM.shownNumbers), and where
    // each item page sits in the plan.
    function numbersFor(plan) {
        const geo = PM.pageGeometry(S.packet, S.table, plan);
        const shown = PM.shownNumbers(plan, geo);
        const at = new Map();
        plan.pages.forEach((p, i) => { if (p.item) at.set(p.item + ':' + p.index, i); });
        return { plan, geo, shown, at };
    }
    // The number layer for physical page `i` (numberLayer). A file page's
    // sheet is the packet's paper; a drawn page's sheet is its own size.
    function numberHtml(nums, i, small) {
        if (i == null || i < 0 || !nums.geo[i] || nums.shown[i] == null) return '';
        const geo = nums.geo[i];
        const paper = PM.PAPER_POINTS[S.packet.options.paper] || PM.PAPER_POINTS.letter;
        const ratio = geo.image ? paper[1] / paper[0] : geo.h / geo.w;
        return numberLayer(geo, nums.shown[i], S.packet.options.number_position, ratio, small);
    }
    // A blank or pad sheet takes its computed size, or the paper while it
    // isn't known.
    function drawnShape(nums, i) {
        const geo = i == null || i < 0 ? null : nums.geo[i];
        return geo ? [geo.w, geo.h] : null;
    }
    function selected(key) {
        return ui.sel.has(key);
    }

    // ---- Generated pages: cover and dividers are flags, drawn from text ----
    // What a cover or divider sheet shows, as the server draws it
    // (pdf_ops/packet.py): the section title, or the cover's fields, with
    // a box for each character the PDF's fonts can't print (PM.pdfText).
    function genSheetInner(kind, section) {
        if (kind === 'divider') {
            const title = PM.pdfText(section.title) || PM.UNTITLED_SECTION;
            return '<span class="pk-gs pk-gs-divider"><b>' + escapeHtml(title) + '</b></span>';
        }
        const c = S.packet.cover || {};
        const t = k => PM.pdfText(c[k]);
        return '<span class="pk-gs pk-gs-cover">'
            + (t('title') ? '<b>' + escapeHtml(t('title')) + '</b>' : '')
            + (t('subtitle') ? '<span>' + escapeHtml(t('subtitle')) + '</span>' : '')
            + (t('date') ? '<small>' + escapeHtml(t('date')) + '</small>' : '')
            + (t('note') ? '<i>' + escapeHtml(t('note')) + '</i>' : '') + '</span>';
    }
    function genSheet(kind, section, extraClass, num) {
        return '<span class="pk-sheet pk-sheet-gen ' + (extraClass || '') + ' pk-' + S.packet.options.paper + '">'
            + genSheetInner(kind, section) + (num || '') + '</span>';
    }
    // The contents page: its rows from the plan, laid out as the
    // server lays them out (pdf_ops/packet.py _render_contents): a heading,
    // then one line per row with its label, a title too wide cut with an
    // ellipsis. `part` is which contents page. In the preview (`links`) each
    // row is a button to its page, as each row is a link in the PDF.
    function contentsSheetInner(plan, part, links) {
        const rows = PM.contentsRows(S.packet, plan).filter(r => r.page === part);
        const tag = links ? 'button type="button"' : 'span';
        const end = links ? 'button' : 'span';
        return '<span class="pk-gc"><b class="pk-gc-head">' + escapeHtml(part ? PM.CONTENTS_HEADING_MORE : PM.CONTENTS_HEADING) + '</b>'
            + rows.map(r => '<' + tag + ' class="pk-gc-row' + (r.kind === 'section' ? ' pk-gc-sec' : '') + (r.indent ? ' pk-gc-in' : '') + '"'
                + (links ? ' data-goto="' + r.index + '" aria-label="Go to ' + escapeHtml(r.title) + (r.label != null ? ', page ' + r.label : '') + '"' : '') + '>'
                + '<span class="pk-gc-t">' + escapeHtml(r.title) + '</span><span class="pk-gc-dots"></span>'
                + '<span class="pk-gc-n">' + (r.label == null ? '' : r.label) + '</span></' + end + '>').join('')
            + '</span>';
    }
    function contentsSheet(plan, part, extraClass, links) {
        return '<span class="pk-sheet pk-sheet-gen pk-sheet-contents ' + (extraClass || '') + ' pk-' + S.packet.options.paper + '">'
            + contentsSheetInner(plan, part, links) + '</span>';
    }
    // Where a cover, contents or divider page sits in the plan, for its card
    // and the outline.
    function genWhere(kind, sectionId, plan) {
        const page = plan.pages.find(p => p.kind === kind && (kind !== 'divider' || p.section === sectionId));
        if (!page) return kind === 'divider' ? 'shows once its section has pages' : '';
        if (kind === 'contents') {
            const n = plan.pages.filter(p => p.kind === 'contents').length;
            return 'not numbered' + (n > 1 ? ', ' + n + ' pages' : '');
        }
        if (page.label == null) return 'not numbered';
        return page.print ? 'p. ' + page.label : 'counts as p. ' + page.label;
    }
    function flagCardHtml(kind, section, plan, nums) {
        const key = kind === 'cover' ? 'g:cover' : kind === 'contents' ? 'g:contents' : 'g:div:' + section.id;
        const what = { cover: 'cover page', contents: 'contents page' }[kind] || 'divider page of ' + PM.sectionName(section);
        const name = { cover: 'Cover page', contents: 'Contents page' }[kind] || 'Divider · ' + PM.sectionName(section);
        const where = genWhere(kind, section && section.id, plan);
        // The contents page has no text of its own to edit: it opens the
        // preview, and the options panel turns it on and off.
        const verb = kind === 'contents' ? 'Preview' : 'Edit';
        return '<div class="pk-card pk-card-gen pk-card-flag" data-key="' + key + '">'
            + '<div class="pk-card-head"><span class="pk-flag-gap" aria-hidden="true"></span>'
            + '<button type="button" class="pk-open" data-act="open" data-fkey="' + key + ':open" aria-label="' + verb + ' ' + escapeHtml(what)
            + (where ? ', ' + escapeHtml(where) : '') + '">'
            + '<span class="pk-thumb">' + (kind === 'contents' ? contentsSheet(plan, 0)
                : genSheet(kind, section, '', kind === 'divider' ? numberHtml(nums, plan.pages.findIndex(p => p.kind === 'divider' && p.section === section.id), true) : '')) + '</span>'
            + '<span class="pk-meta"><span class="pk-name">' + escapeHtml(name) + '</span><span class="pk-sub">'
            + '<span class="pk-badge">' + { cover: 'COVER', contents: 'CONTENTS', divider: 'DIVIDER' }[kind] + '</span><span class="pk-gen">generated</span>'
            + (where ? '<span>' + escapeHtml(where) + '</span>' : '') + '<span class="pk-edit">' + (kind === 'contents' ? 'Preview' : 'Edit text') + '</span></span></span></button>'
            + '<span class="pk-actions"><button type="button" class="pk-ibtn pk-remove" data-act="genremove" data-fkey="' + key + ':remove" aria-label="Remove ' + escapeHtml(what) + '" title="Remove">'
            + '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg></button></span>'
            + '</div></div>';
    }
    function sectionHeadHtml(section, count, collapsed, plan, n, total) {
        const id = section.id;
        const name = PM.sectionName(section);
        const info = plan.sections[id];
        const where = info && info.label != null ? 'from p. ' + info.label : (count ? 'no pages yet' : 'empty');
        return '<div class="pk-sec-head">'
            + '<h2 class="pk-sr">' + escapeHtml(name) + '</h2>'
            + '<button type="button" class="pk-ibtn pk-sec-toggle" data-act="collapse" data-fkey="s:' + id + ':collapse" aria-expanded="' + !collapsed
            + '" aria-label="' + (collapsed ? 'Show' : 'Hide') + ' the contents of ' + escapeHtml(name) + '" title="' + (collapsed ? 'Show contents' : 'Hide contents') + '">'
            + '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"' + (collapsed ? ' class="pk-left-turn"' : '') + '><path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></button>'
            + '<input type="text" class="pk-sec-name" data-fkey="s:' + id + ':name" value="' + escapeHtml(section.title || '') + '" placeholder="' + escapeHtml(PM.UNTITLED_SECTION)
            + '" maxlength="' + PM.TEXT_MAX.section + '" autocomplete="off" aria-label="Name of section ' + n + ' of ' + total + '">'
            + '<span class="pk-sec-meta">' + plural(count, 'item') + ' · ' + where + '</span>'
            + '<button type="button" class="pk-ibtn" data-act="secmenu" data-fkey="s:' + id + ':menu" aria-haspopup="menu" aria-label="Section actions for ' + escapeHtml(name) + '" title="Section actions">'
            + '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><g fill="currentColor"><circle cx="3" cy="8" r="1.5"/><circle cx="8" cy="8" r="1.5"/><circle cx="13" cy="8" r="1.5"/></g></svg></button>'
            + '</div>';
    }

    function cardHtml(entry, filePos, fileCount, plan, cnt, nums) {
        const { item, section, i } = entry;
        const key = 'c:' + item.id;
        const info = plan.items[item.id];
        const isBlank = item.kind === 'blank';
        const row = rowOf(item);
        const status = statusOf(item);
        const name = isBlank ? 'Blank page' : item.label;
        const refs = isBlank ? [] : PM.itemRefs(item, cnt);
        const n = isBlank ? 1 : refs.length;
        const expanded = !isBlank && status === 'ready' && (ui.allPages || ui.expanded.has(item.id));
        const held = ui.grab && ui.grab.key === key;
        const err = ui.buildErrors.get(item.id);
        const text = statusText(status, row, S.packet.options.paper, !isBlank && files.has(item.hash));
        const ctx = isBlank ? 'blank page' : name;
        const type = isBlank ? 'NEW' : ((row && row.type) || PM.fileType(item.label) || 'file').toUpperCase();
        // The thumbnail shows the item's first page, with its number.
        const first = nums.at.get(item.id + ':0');
        let thumb;
        if (isBlank) thumb = sheet(0, '', 'pk-sheet-blank', numberHtml(nums, first, true), drawnShape(nums, first));
        else if (status === 'ready' && refs.length) thumb = sheet(refs[0].rot, imgTag(row, refs[0].src, 160, pageName(item, refs[0])), '', numberHtml(nums, first, true));
        else thumb = '<span class="pk-sheet pk-sheet-wait pk-' + S.packet.options.paper + '"></span>';
        const sub = [
            '<span class="pk-badge">' + escapeHtml(type) + '</span>',
            isBlank ? '<span class="pk-gen">generated</span>' : '',
            status === 'ready' || isBlank ? '<span>' + plural(n, 'page') + '</span>' : '',
            info ? '<span>' + rangeText(info) + '</span>' : '',
            row && row.bytes && status === 'ready' ? '<span>' + formatMb(row.bytes) + '</span>' : '',
        ].join('');
        const errText = err ? itemCodeText(err) : '';
        const msgButtons = [];
        if (!isBlank && (status === 'failed') && files.has(item.hash) && row && row.reason !== 'type' && row.reason !== 'csrf') {
            msgButtons.push('<button type="button" class="pk-btn pk-small" data-act="retry">Retry</button>');
        }
        if (!isBlank && (status === 'expired' || (status === 'stale' && !files.has(item.hash)) || ['expired', 'stale', 'out_of_range', 'unreadable'].includes(err))) {
            msgButtons.push('<button type="button" class="pk-btn pk-small" data-act="readd" aria-label="Re-add ' + escapeHtml(name) + '">Re-add</button>');
        }
        if (status === 'failed' || status === 'expired') {
            msgButtons.push('<button type="button" class="pk-btn pk-small" data-act="remove">Remove</button>');
        }
        const msg = text || errText
            ? '<div class="pk-cardmsg' + (status === 'failed' || status === 'expired' || err ? ' pk-bad' : '') + '"><span class="pk-cardmsg-text">'
                + escapeHtml(errText || text) + '</span>' + msgButtons.join('') + '</div>'
            : '';
        let pages = '';
        if (expanded) {
            pages = '<div class="pk-pages" data-item="' + item.id + '" role="group" aria-label="Pages of ' + escapeHtml(name) + '">'
                + refs.map((ref, index) => tileHtml(item, row, ref, index, plan, nums)).join('') + '</div>';
        }
        const position = 'file ' + filePos + ' of ' + fileCount;
        return '<div class="pk-card' + (isBlank ? ' pk-card-gen' : '') + (selected(key) ? ' pk-sel' : '')
            + (held ? ' pk-held' : '') + '" data-item="' + item.id + '" data-key="' + key + '">'
            + '<div class="pk-card-head">'
            + '<span class="pk-handle" role="application" tabindex="0" data-fkey="' + key + ':handle" aria-roledescription="drag handle" aria-label="Move ' + escapeHtml(ctx) + ', ' + position
            + '. Space picks it up, arrow keys move it, Space drops."><svg viewBox="0 0 10 16" width="10" height="16" aria-hidden="true" focusable="false"><g fill="currentColor"><circle cx="2.5" cy="3" r="1.4"/><circle cx="7.5" cy="3" r="1.4"/><circle cx="2.5" cy="8" r="1.4"/><circle cx="7.5" cy="8" r="1.4"/><circle cx="2.5" cy="13" r="1.4"/><circle cx="7.5" cy="13" r="1.4"/></g></svg></span>'
            + '<input type="checkbox" class="pk-check" data-fkey="' + key + ':check"' + (selected(key) ? ' checked' : '') + ' aria-label="Select ' + escapeHtml(ctx) + '">'
            + '<button type="button" class="pk-open" data-act="open" data-fkey="' + key + ':open" aria-label="Preview ' + escapeHtml(ctx) + ', '
            + (isBlank || status === 'ready' ? plural(n, 'page') : escapeHtml(text || status)) + ', ' + position + '">'
            + '<span class="pk-thumb">' + thumb + '</span>'
            + '<span class="pk-meta"><span class="pk-name">' + escapeHtml(name) + '</span><span class="pk-sub">' + sub + '</span></span></button>'
            + '<span class="pk-actions">'
            + (!isBlank && status === 'ready' && !ui.allPages
                ? '<button type="button" class="pk-ibtn" data-act="expand" data-fkey="' + key + ':expand" aria-expanded="' + expanded + '" aria-label="' + (expanded ? 'Hide' : 'Show') + ' pages of ' + escapeHtml(name) + '" title="' + (expanded ? 'Hide pages' : 'Show pages') + '">'
                    + '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false" class="' + (expanded ? 'pk-up' : '') + '"><path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></button>'
                : '')
            + '<button type="button" class="pk-ibtn" data-act="menu" data-fkey="' + key + ':menu" aria-haspopup="menu" aria-label="Move ' + escapeHtml(ctx) + '" title="Move">'
            + '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><g fill="currentColor"><circle cx="3" cy="8" r="1.5"/><circle cx="8" cy="8" r="1.5"/><circle cx="13" cy="8" r="1.5"/></g></svg></button>'
            + '<button type="button" class="pk-ibtn pk-remove" data-act="remove" data-fkey="' + key + ':remove" aria-label="Remove ' + escapeHtml(ctx) + '" title="Remove">'
            + '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg></button>'
            + '</span></div>' + msg + pages
            + '<button type="button" class="pk-plus" data-act="plus" data-section="' + section.id + '" data-index="' + (i + 1) + '" data-fkey="' + key + ':plus" aria-haspopup="menu" aria-label="Insert after ' + escapeHtml(ctx) + '">+</button>'
            + '</div>';
    }

    function tileHtml(item, row, ref, index, plan, nums) {
        const key = 'p:' + item.id + ':' + index;
        const at = nums.at.get(item.id + ':' + index);
        const physical = at == null ? -1 : at;
        const label = physical === -1 ? null : plan.pages[physical].label;
        const src = pageName(item, ref);
        const ctx = 'page ' + (ref.src + 1) + ' of ' + item.label;
        const held = ui.grab && ui.grab.key === key;
        return '<div class="pk-tile' + (selected(key) ? ' pk-sel' : '') + (held ? ' pk-held' : '') + '" data-item="' + item.id + '" data-index="' + index + '" data-key="' + key + '">'
            + '<button type="button" class="pk-tile-open" data-act="open" data-fkey="' + key + ':open" aria-label="Preview ' + escapeHtml(ctx)
            + (label != null ? ', packet page ' + label : '') + (ref.rot ? ', rotated ' + ref.rot + ' degrees' : '') + '">'
            + sheet(ref.rot, imgTag(row, ref.src, 160, src), '', numberHtml(nums, physical, true)) + '</button>'
            + '<input type="checkbox" class="pk-check" data-fkey="' + key + ':check"' + (selected(key) ? ' checked' : '') + ' aria-label="Select ' + escapeHtml(ctx) + '">'
            + '<span class="pk-tile-foot">'
            + '<span class="pk-handle" role="application" tabindex="0" data-fkey="' + key + ':handle" aria-roledescription="drag handle" aria-label="Move ' + escapeHtml(ctx) + '. Space picks it up, arrow keys move it, Space drops.">'
            + '<svg viewBox="0 0 10 16" width="8" height="13" aria-hidden="true" focusable="false"><g fill="currentColor"><circle cx="2.5" cy="3" r="1.4"/><circle cx="7.5" cy="3" r="1.4"/><circle cx="2.5" cy="8" r="1.4"/><circle cx="7.5" cy="8" r="1.4"/><circle cx="2.5" cy="13" r="1.4"/><circle cx="7.5" cy="13" r="1.4"/></g></svg></span>'
            + '<span class="pk-tile-cap">' + (label != null ? 'p. ' + label : '') + '<span class="pk-src">' + escapeHtml(src) + '</span></span>'
            + '<button type="button" class="pk-ibtn pk-tiny" data-act="menu" data-fkey="' + key + ':menu" aria-haspopup="menu" aria-label="Move ' + escapeHtml(ctx) + '" title="Move">'
            + '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false"><g fill="currentColor"><circle cx="3" cy="8" r="1.5"/><circle cx="8" cy="8" r="1.5"/><circle cx="13" cy="8" r="1.5"/></g></svg></button>'
            + '</span></div>';
    }

    // ---- The grid view ----
    // One CSS grid of tiles in packet order, its tile size from the slider.
    function gridClasses() {
        return (ui.tile < 160 ? ' pk-gsmall' : '') + (ui.tile < 150 ? ' pk-gtiny' : '');
    }
    const ICON = {
        grip: '<svg viewBox="0 0 10 16" width="10" height="16" aria-hidden="true" focusable="false"><g fill="currentColor"><circle cx="2.5" cy="3" r="1.4"/><circle cx="7.5" cy="3" r="1.4"/><circle cx="2.5" cy="8" r="1.4"/><circle cx="7.5" cy="8" r="1.4"/><circle cx="2.5" cy="13" r="1.4"/><circle cx="7.5" cy="13" r="1.4"/></g></svg>',
        more: '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><g fill="currentColor"><circle cx="3" cy="8" r="1.5"/><circle cx="8" cy="8" r="1.5"/><circle cx="13" cy="8" r="1.5"/></g></svg>',
        x: '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
        down: '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    };
    // Which of Retry, Re-add and Remove a file that isn't ready offers,
    // by the list card's rules.
    function statusActs(item, status, err, row) {
        const acts = [];
        if (item.kind === 'blank') return acts;
        if (status === 'failed' && files.has(item.hash) && row && row.reason !== 'type' && row.reason !== 'csrf') acts.push('retry');
        if (status === 'expired' || (status === 'stale' && !files.has(item.hash)) || ['expired', 'stale', 'out_of_range', 'unreadable'].includes(err)) acts.push('readd');
        if (status === 'failed' || status === 'expired') acts.push('remove');
        return acts;
    }
    // A section's colour as inline custom properties ('' with one section),
    // plus `extra` declarations.
    function secStyle(sectionId, show, extra) {
        const c = show ? sectionColour(sectionId) : null;
        const css = (c ? '--sec:' + c.colour + ';--sec-ink:' + c.text + ';' : '') + (extra || '');
        return css ? ' style="' + css + '"' : '';
    }
    // The folder tab on a section's first tile: its name as a heading, its
    // file count, its menu and the fold arrow. A folded section's tile keeps
    // its menu in its pill, so its tab holds the arrow alone.
    function sectionMenuBtn(section, cls) {
        const name = PM.sectionName(section);
        return '<button type="button" class="' + cls + '" data-act="secmenu" data-fkey="s:' + section.id + ':menu" aria-haspopup="menu" aria-label="Section actions for ' + escapeHtml(name) + '" title="Section actions">' + ICON.more + '</button>';
    }
    function gridTabHtml(section, count, folded) {
        const name = PM.sectionName(section);
        const verb = folded ? 'Expand' : 'Collapse';
        return '<span class="pk-gtab" title="' + escapeHtml(name + ', ' + plural(count, 'file')) + '">'
            + '<h2 class="pk-gtab-name">' + escapeHtml(name) + '</h2><span class="pk-gtab-cnt">' + count + '</span>'
            + (folded ? '' : sectionMenuBtn(section, 'pk-gtab-btn'))
            + '<button type="button" class="pk-gtab-btn pk-gfold-btn" data-act="collapse" data-fkey="s:' + section.id + ':collapse" aria-expanded="' + !folded
            + '" aria-label="' + verb + ' ' + escapeHtml(name) + '" title="' + verb + ' ' + escapeHtml(name) + '">' + ICON.down + '</button></span>';
    }
    // The pages a section's files take, as "pp. 12 to 31", or ''.
    function sectionPagesText(entries, plan) {
        const infos = entries.map(e => plan.items[e.item.id]).filter(info => info && info.label != null);
        if (!infos.length) return '';
        const a = infos[0];
        const b = infos[infos.length - 1];
        const from = a.label;
        const to = b.label + (b.last - b.first);
        return from === to ? 'p. ' + from : 'pp. ' + from + ' to ' + to;
    }
    // A folded section: one stack of stacks in its colour. The face shows
    // the first files' first pages (three and "+N", or up to four), the
    // count and the file numbers; a click on it, or Enter or Space, opens
    // the section whatever the modifiers, so it is never a selection. Its
    // divider folds with it. No checkbox and no + pill.
    function gridFoldHtml(section, entries, firstPos, plan, cnt, ctx) {
        const name = PM.sectionName(section);
        const n = entries.length;
        const shown = n > 4 ? entries.slice(0, 3) : entries;
        const mosaic = shown.map(({ item }) => {
            if (item.kind === 'blank') return sheet(0, '', 'pk-sheet-blank');
            const refs = statusOf(item) === 'ready' ? PM.itemRefs(item, cnt) : [];
            if (!refs.length) return '<span class="pk-sheet pk-sheet-wait pk-' + S.packet.options.paper + '"></span>';
            return sheet(refs[0].rot, imgTag(rowOf(item), refs[0].src, 160, ''));
        }).join('') + (n > 4 ? '<span class="pk-gmore pk-' + S.packet.options.paper + '">+' + (n - 3) + '</span>' : '');
        const files = n === 0 ? 'No files' : n === 1 ? 'File ' + firstPos : 'Files ' + firstPos + ' to ' + (firstPos + n - 1);
        const pages = sectionPagesText(entries, plan);
        const about = plural(n, 'file') + (n ? ', ' + files.toLowerCase() : '') + (pages ? ', ' + pages : '');
        const position = 'section ' + ctx.position + ' of ' + ctx.sections;
        const held = ui.grab && ui.grab.key === 'f:' + section.id;
        return '<div class="pk-gcell pk-gfold' + (held ? ' pk-held' : '') + '" data-key="f:' + section.id + '" data-section="' + section.id + '" data-files="' + n + '"' + secStyle(section.id, true) + '>'
            + gridTabHtml(section, n, true)
            + '<button type="button" class="pk-gfold-face" data-act="collapse" data-fkey="f:' + section.id + ':open" aria-expanded="false" aria-label="Expand ' + escapeHtml(name) + ', ' + about
            + '" title="Expand ' + escapeHtml(name) + '">'
            + '<span class="pk-paper"><span class="pk-gly pk-gly4"></span><span class="pk-gly pk-gly3"></span><span class="pk-gly pk-gly2"></span><span class="pk-gly pk-gly1"></span>'
            + '<span class="pk-gface pk-' + S.packet.options.paper + '"><span class="pk-gmos">' + mosaic + '</span>'
            + '<span class="pk-gfl"><span class="pk-gbig">' + n + '<span>' + (n === 1 ? 'file' : 'files') + '</span></span><span class="pk-grng">' + files + '</span></span></span></span></button>'
            // The caption: the grip, then the name and sub line, which a
            // mouse click also opens by (the face is the keyboard's way).
            + '<div class="pk-gcap"><span class="pk-handle pk-ggrip pk-gfold-grip" role="application" tabindex="0" data-fkey="f:' + section.id + ':handle" aria-roledescription="drag handle" aria-label="Move section '
            + escapeHtml(name) + ', ' + position + '. Space picks it up, arrow keys move it, Space drops." title="Drag to move the whole section">' + ICON.grip + '</span>'
            + '<span class="pk-gname" data-act="collapse">' + escapeHtml(name) + '</span></div>'
            + '<span class="pk-gsub" data-act="collapse"><span><b>' + plural(n, 'file') + '</b>' + (pages ? ', ' + pages : '') + '</span></span>'
            + '<span class="pk-gpill">' + sectionMenuBtn(section, 'pk-ibtn') + '</span>'
            + '</div>';
    }
    function gridTileHtml(entry, filePos, fileCount, plan, cnt, nums, ctx) {
        const { item, section, i } = entry;
        const key = 'c:' + item.id;
        const info = plan.items[item.id];
        const isBlank = item.kind === 'blank';
        const row = rowOf(item);
        const status = statusOf(item);
        const name = isBlank ? 'Blank page' : item.label;
        const what = isBlank ? 'blank page' : name;
        const refs = isBlank ? [] : PM.itemRefs(item, cnt);
        const n = isBlank ? 1 : refs.length;
        const ready = isBlank || status === 'ready';
        const held = ui.grab && ui.grab.key === key;
        const err = ui.buildErrors.get(item.id);
        const text = statusText(status, row, S.packet.options.paper, !isBlank && files.has(item.hash));
        const errText = err ? itemCodeText(err) : '';
        const bad = status === 'failed' || status === 'expired' || !!err;
        const type = isBlank ? 'NEW' : ((row && row.type) || PM.fileType(item.label) || 'file').toUpperCase();
        const first = nums.at.get(item.id + ':0');
        let face;
        if (isBlank) face = sheet(0, '', 'pk-sheet-blank', numberHtml(nums, first, true), drawnShape(nums, first));
        else if (status === 'ready' && refs.length) face = sheet(refs[0].rot, imgTag(row, refs[0].src, ui.thumbW, pageName(item, refs[0])), '', numberHtml(nums, first, true));
        else face = '<span class="pk-sheet pk-sheet-wait pk-gwait pk-' + S.packet.options.paper + '"><span class="pk-gwait-text">' + escapeHtml(errText || text || status) + '</span></span>';
        const showPages = !isBlank && status === 'ready' && n > 1;
        const panelOpen = !isBlank && status === 'ready' && ui.panel === item.id;
        const acts = statusActs(item, status, err, row);
        const sub = '<span class="pk-gtype">' + escapeHtml(type) + '</span>'
            + (info ? '<b>' + rangeText(info) + '</b>' : '')
            + (ready ? '<span class="pk-gcount">' + plural(n, 'page') + '</span>' : '');
        const tip = name + (ready ? ' · ' + plural(n, 'page') : '') + (row && row.bytes && status === 'ready' ? ' · ' + formatMb(row.bytes) : '');
        const position = 'file ' + filePos + ' of ' + fileCount;
        const inSec = ctx.showSections ? ', in ' + PM.sectionName(section) : '';
        const cls = 'pk-gcell pk-gtile' + (n > 1 && ready ? ' pk-gmulti' : '') + (ctx.tab ? ' pk-gfirst' : '') + (showPages ? ' pk-ghasshow' : '')
            + (selected(key) ? ' pk-sel' : '') + (held ? ' pk-held' : '') + (bad ? ' pk-gbad' : '') + (panelOpen ? ' pk-gpanelopen' : '');
        return '<div class="' + cls + '" data-item="' + item.id + '" data-key="' + key + '" data-section="' + section.id + '"' + secStyle(section.id, ctx.showSections) + '>'
            + (ctx.tab ? gridTabHtml(section, ctx.count) : '')
            + '<span class="pk-handle pk-ggrip" role="application" tabindex="0" data-fkey="' + key + ':handle" aria-roledescription="drag handle" aria-label="Move ' + escapeHtml(what) + ', ' + position
            + '. Space picks it up, arrow keys move it, Space drops." title="Drag to move">' + ICON.grip + '</span>'
            + '<input type="checkbox" class="pk-check" data-fkey="' + key + ':check"' + (selected(key) ? ' checked' : '') + ' aria-label="Select ' + escapeHtml(what) + '">'
            + '<button type="button" class="pk-gopen" data-act="open" data-fkey="' + key + ':open" title="' + escapeHtml(tip) + '" aria-label="Preview ' + escapeHtml(what) + ', '
            + (ready ? plural(n, 'page') : escapeHtml(errText || text || status)) + ', ' + position + inSec + '">'
            + '<span class="pk-paper">' + face + '</span>'
            + '<span class="pk-gcap"><span class="pk-gdot" aria-hidden="true"></span><span class="pk-gnum">' + filePos + '</span><span class="pk-gname">' + breakableName(name) + '</span></span>'
            + '<span class="pk-gsub">' + sub + '</span></button>'
            + (acts.length ? '<span class="pk-gacts">' + acts.map(a => '<button type="button" class="pk-btn pk-small" data-act="' + a + '"'
                + (a === 'readd' ? ' aria-label="Re-add ' + escapeHtml(name) + '"' : '') + '>' + { retry: 'Retry', readd: 'Re-add', remove: 'Remove' }[a] + '</button>').join('') + '</span>' : '')
            + '<span class="pk-gpill">'
            + (showPages ? '<button type="button" class="pk-ibtn pk-gshow" data-act="expand" data-fkey="' + key + ':expand" aria-expanded="' + panelOpen + '"' + (panelOpen ? ' aria-controls="pkPanel"' : '')
                + ' aria-label="' + (panelOpen ? 'Hide' : 'Show') + ' pages of ' + escapeHtml(name) + '" title="' + (panelOpen ? 'Hide' : 'Show') + ' pages">' + ICON.down + '</button>' : '')
            + '<button type="button" class="pk-ibtn" data-act="menu" data-fkey="' + key + ':menu" aria-haspopup="menu" aria-label="Move ' + escapeHtml(what) + '" title="Move">' + ICON.more + '</button>'
            + '<button type="button" class="pk-ibtn pk-remove" data-act="remove" data-fkey="' + key + ':remove" aria-label="Remove ' + escapeHtml(what) + '" title="Remove">' + ICON.x + '</button></span>'
            + (ctx.packetFirst ? '<button type="button" class="pk-gplus pk-gplus-start" data-act="plus" data-section="' + section.id + '" data-index="0" data-fkey="' + key + ':plusstart" aria-haspopup="menu" aria-label="Insert at the start of the packet">+</button>' : '')
            + '<button type="button" class="pk-gplus" data-act="plus" data-section="' + section.id + '" data-index="' + (i + 1) + '" data-fkey="' + key + ':plus" aria-haspopup="menu" aria-label="Insert after ' + escapeHtml(what) + '">+</button>'
            + '</div>';
    }
    // Cover, contents and divider pages: generated tiles at their plan places.
    // A one-word name that must break breaks before its extension, not
    // mid-word; a name with spaces breaks at a space as usual.
    function breakableName(name) {
        const dot = name.lastIndexOf('.');
        return dot > 0 && !/\s/.test(name) ? escapeHtml(name.slice(0, dot)) + '<wbr>' + escapeHtml(name.slice(dot)) : escapeHtml(name);
    }

    function gridGenHtml(kind, section, plan, nums, ctx) {
        const key = kind === 'cover' ? 'g:cover' : kind === 'contents' ? 'g:contents' : 'g:div:' + section.id;
        const what = { cover: 'cover page', contents: 'contents page' }[kind] || 'divider page of ' + PM.sectionName(section);
        const name = { cover: 'Cover page', contents: 'Contents page' }[kind] || 'Divider';
        const where = genWhere(kind, section && section.id, plan);
        const face = kind === 'contents' ? contentsSheet(plan, 0)
            : genSheet(kind, section, '', kind === 'divider' ? numberHtml(nums, plan.pages.findIndex(p => p.kind === 'divider' && p.section === section.id), true) : '');
        const verb = kind === 'contents' ? 'Preview' : 'Edit';
        const cls = kind === 'divider' ? 'pk-gcell pk-gdiv' + (ctx.tab ? ' pk-gfirst' : '') : 'pk-gcell pk-ggen';
        return '<div class="' + cls + '" data-key="' + key + '"' + (section ? ' data-section="' + section.id + '"' + secStyle(section.id, ctx.showSections) : '') + '>'
            + (ctx.tab ? gridTabHtml(section, ctx.count) : '')
            + '<button type="button" class="pk-gopen pk-ggen-open" data-act="open" data-fkey="' + key + ':open" aria-label="' + verb + ' ' + escapeHtml(what) + (where ? ', ' + escapeHtml(where) : '') + '">'
            + '<span class="pk-paper">' + face + '</span>'
            + '<span class="pk-gcap"><span class="pk-gdot" aria-hidden="true"></span><span class="pk-gname">' + escapeHtml(name) + '</span></span>'
            + '<span class="pk-gsub"><span class="pk-gtype">generated</span>' + (where ? '<b>' + escapeHtml(where) + '</b>' : '') + '</span></button>'
            + '<span class="pk-gpill"><button type="button" class="pk-ibtn pk-remove" data-act="genremove" data-fkey="' + key + ':remove" aria-label="Remove ' + escapeHtml(what) + '" title="Remove">' + ICON.x + '</button></span>'
            + '</div>';
    }
    // A section with no file drawn: a dashed sheet a drop fills. `reserve`
    // draws the hidden one every section with files keeps for a drag.
    function gridEmptyHtml(section, ctx, reserve) {
        return '<div class="pk-gcell pk-gempty' + (ctx.tab ? ' pk-gfirst' : '') + '" data-section="' + section.id + '"' + secStyle(section.id, ctx.showSections, reserve ? 'display:none' : '') + '>'
            + (ctx.tab ? gridTabHtml(section, 0) : '')
            + '<span class="pk-paper"><span class="pk-sheet pk-gempty-sheet pk-' + S.packet.options.paper + '"><span>No files yet. Drag files here, or use Move to section.</span></span></span>'
            + '<span class="pk-gcap"><span class="pk-gdot" aria-hidden="true"></span><span class="pk-gname">' + escapeHtml(ctx.showSections ? PM.sectionName(section) : 'Empty') + '</span></span>'
            + '</div>';
    }
    // The pages panel: the file `ui.panel` names, while it is a ready file.
    function panelFile() {
        const found = ui.panel ? PM.findItem(S.packet, ui.panel) : null;
        return found && found.item.kind === 'file' && statusOf(found.item) === 'ready' && !isFolded(found.section.id) ? found : null;
    }
    // Its page tiles, as the expanded card draws them, floating over the
    // grid under the file's row (placePanel puts it there).
    function gridPanelHtml(plan, nums, cnt) {
        const found = panelFile();
        if (!found) return '';
        const { item, section } = found;
        const row = rowOf(item);
        const refs = PM.itemRefs(item, cnt);
        const name = escapeHtml(item.label);
        return '<div class="pk-gpanel" id="pkPanel" role="region" aria-label="Pages of ' + name + '" data-panel="' + item.id + '"' + secStyle(section.id, S.packet.sections.length > 1) + '>'
            + '<span class="pk-gpanel-notch" aria-hidden="true"></span>'
            + '<div class="pk-gpanel-head"><span class="pk-gpanel-title">Pages of <b>' + name + '</b></span>'
            + '<span class="pk-hint">' + plural(refs.length, 'page') + '. Drag to reorder, or use a page’s … menu to move it to another file.</span>'
            + '<button type="button" class="pk-ibtn pk-gpanel-close" data-act="panelclose" data-fkey="panel:close" aria-label="Close pages of ' + name + '" title="Close pages of ' + name + '">' + ICON.x + '</button></div>'
            + '<div class="pk-pages" data-item="' + item.id + '" role="group" aria-label="Pages of ' + name + '">'
            + refs.map((ref, index) => tileHtml(item, row, ref, index, plan, nums)).join('') + '</div></div>';
    }
    // Under the open file's row, as wide as the grid's tracks, the notch
    // over the file. The list grows when the panel runs past its end.
    function placePanel() {
        const panel = $('#pkPanel');
        const grid = $('#pkGrid');
        list.style.paddingBottom = '';
        if (!panel || !grid) return;
        const tile = grid.querySelector(':scope > [data-item="' + ui.panel + '"]');
        if (!tile) { panel.hidden = true; return; }
        const lr = list.getBoundingClientRect();
        const gr = grid.getBoundingClientRect();
        const tr = tile.getBoundingClientRect();
        const width = gr.width - (parseFloat(getComputedStyle(grid).paddingRight) || 0);
        const top = tr.bottom - lr.top + 12;
        panel.style.top = top + 'px';
        panel.style.left = (gr.left - lr.left) + 'px';
        panel.style.width = width + 'px';
        panel.style.setProperty('--notch', Math.max(18, Math.min(width - 18, tr.left + tr.width / 2 - gr.left)) + 'px');
        const over = top + panel.offsetHeight + 16 - lr.height;
        if (over > 0) list.style.paddingBottom = over + 'px';
    }
    // Close the panel: its page keys leave the selection, since nothing
    // draws them now. `light` closes it without a render, for a press
    // outside, so the press still reaches what it was aimed at.
    function dropPanel() {
        const id = ui.panel;
        ui.panel = null;
        const before = ui.sel.size;
        Array.from(ui.sel).forEach(k => { if (k[0] === 'p' && k.split(':')[1] === id) ui.sel.delete(k); });
        if (ui.anchor && ui.anchor[0] === 'p' && ui.anchor.split(':')[1] === id) ui.anchor = null;
        if (before && !ui.sel.size) ui.selecting = false;
    }
    function closePanel(light) {
        const id = ui.panel;
        if (!id) return;
        const panel = $('#pkPanel');
        const hadFocus = !!panel && panel.contains(document.activeElement);
        dropPanel();
        if (light) {
            if (panel) panel.remove();
            list.style.paddingBottom = '';
            const btn = list.querySelector('[data-fkey="c:' + id + ':expand"]');
            if (btn) showPagesLabel(btn, false);
            const tile = list.querySelector('#pkGrid > [data-item="' + id + '"]');
            if (tile) tile.classList.remove('pk-gpanelopen');
            app.classList.toggle('pk-selecting', ui.selecting || ui.sel.size > 0);
            renderBulk();
            return;
        }
        if (hadFocus) ui.focusKey = panelReturnKey(id);
        render();
    }
    // Focus after the panel closes: its Show pages button, or the tile's …
    // menu when the tile is too small for that button.
    function panelReturnKey(id) {
        const btn = list.querySelector('[data-fkey="c:' + id + ':expand"]');
        return btn && btn.offsetParent ? 'c:' + id + ':expand' : 'c:' + id + ':menu';
    }
    function showPagesLabel(btn, open) {
        const name = describeItem(btn.closest('[data-item]').dataset.item);
        btn.setAttribute('aria-expanded', String(open));
        btn.setAttribute('aria-label', (open ? 'Hide' : 'Show') + ' pages of ' + name);
        btn.setAttribute('title', open ? 'Hide pages' : 'Show pages');
        if (open) btn.setAttribute('aria-controls', 'pkPanel'); else btn.removeAttribute('aria-controls');
    }
    function gridHtml(plan, nums, cnt, order) {
        const showSections = S.packet.sections.length > 1;
        const fileCount = order.length;
        let filePos = 0;
        const out = [];
        if (S.packet.cover) out.push(gridGenHtml('cover', null, plan, nums, {}));
        if (S.packet.options.contents) out.push(gridGenHtml('contents', null, plan, nums, {}));
        S.packet.sections.forEach((section, k) => {
            const entries = order.filter(e => e.section === section);
            const base = { showSections, count: entries.length };
            if (showSections && ui.collapsed.has(section.id)) {
                out.push(gridFoldHtml(section, entries, filePos + 1, plan, cnt, { position: k + 1, sections: S.packet.sections.length }));
                filePos += entries.length;
                return;
            }
            let tab = showSections;
            if (section.divider) {
                out.push(gridGenHtml('divider', section, plan, nums, Object.assign({}, base, { tab })));
                tab = false;
            }
            entries.forEach(e => {
                out.push(gridTileHtml(e, ++filePos, fileCount, plan, cnt, nums, Object.assign({}, base, { tab, packetFirst: filePos === 1 })));
                tab = false;
            });
            out.push(gridEmptyHtml(section, Object.assign({}, base, { tab }), entries.length > 0));
        });
        out.push('<div class="pk-gcell pk-gend"><button type="button" class="pk-gend-btn" data-act="addend" data-fkey="g:end"><b aria-hidden="true">+</b>Drop files here<br>or Add files</button></div>');
        const folded = S.packet.sections.filter(sec => ui.collapsed.has(sec.id)).length;
        const foldBtn = (all, label, path) => '<button type="button" class="pk-btn pk-quiet" data-act="' + (all ? 'collapseall' : 'expandall') + '" data-fkey="g:' + (all ? 'collapseall' : 'expandall') + '"'
            + ((all ? folded === S.packet.sections.length : folded === 0) ? ' aria-disabled="true"' : '') + '>'
            + '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false"><rect x="2" y="2" width="12" height="12" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="' + path + '" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>' + label + '</button>';
        const legend = showSections
            ? '<div class="pk-glegend"><div class="pk-glegend-list"><span class="pk-sr">Section colours: </span>' + S.packet.sections.map(sec => '<span class="pk-gleg"' + secStyle(sec.id, true) + '><i aria-hidden="true"></i>' + escapeHtml(PM.sectionName(sec)) + '</span>').join('') + '</div>'
                + '<span class="pk-gfolds" role="group" aria-label="Sections">' + foldBtn(true, 'Collapse all', 'M5 8h6') + foldBtn(false, 'Expand all', 'M5 8h6M8 5v6') + '</span></div>'
            : '';
        return legend + '<div class="pk-grid' + gridClasses() + (showSections ? ' pk-gsections' : '') + '" id="pkGrid" style="--tile:' + ui.tile + 'px">' + out.join('') + '</div>'
            + gridPanelHtml(plan, nums, cnt);
    }
    // A tab runs on over the next tile's top edge when that tile is in the
    // same row and has no tab of its own.
    function widenTabs() {
        const grid = $('#pkGrid');
        if (!grid) return;
        grid.querySelectorAll('.pk-gtab').forEach(tab => {
            const cell = tab.parentElement;
            let next = cell.nextElementSibling;
            while (next && next.style.display === 'none') next = next.nextElementSibling;
            tab.classList.toggle('pk-gwide', !!next && next.offsetTop === cell.offsetTop && !next.querySelector('.pk-gtab') && !next.classList.contains('pk-gend'));
        });
    }
    // The grid as drawn, as gridSlot's cells, with their elements: hidden
    // reserve tiles and the tiles `skip` names (the ones being moved) left
    // out, so a file's index counts its section without them. `boxes` adds
    // each cell's box for gridDropTarget.
    function gridCells(skip, boxes) {
        const grid = $('#pkGrid');
        const cells = [];
        const els = [];
        if (!grid) return { cells, els };
        const seen = new Map();
        Array.from(grid.children).forEach(el => {
            if (el.style.display === 'none' || (skip && skip.has(el.dataset.key))) return;
            const section = el.dataset.section;
            let cell;
            if (el.classList.contains('pk-gtile')) {
                const index = seen.get(section) || 0;
                seen.set(section, index + 1);
                cell = { kind: 'file', section, index };
            } else if (el.classList.contains('pk-gfold')) cell = { kind: 'folded', section, count: Number(el.dataset.files) };
            else if (el.classList.contains('pk-gdiv')) cell = { kind: 'divider', section };
            else if (el.classList.contains('pk-gempty')) cell = { kind: 'empty', section };
            else if (el.classList.contains('pk-ggen')) cell = { kind: 'gen' };
            else if (el.classList.contains('pk-gend')) cell = { kind: 'end' };
            else return;
            if (boxes) {
                const r = el.getBoundingClientRect();
                Object.assign(cell, { left: r.left, top: r.top, right: r.right, bottom: r.bottom });
            }
            cells.push(cell);
            els.push(el);
        });
        return { cells, els };
    }
    // Columns and their width as drawn, or null outside the grid view.
    function gridLayout() {
        const grid = ui.view === 'grid' ? $('#pkGrid') : null;
        return grid ? gridTracks(getComputedStyle(grid).gridTemplateColumns) : null;
    }
    // After a render, a slider move or a resize: the tile size, the small
    // classes, the "N a row" readout, and the thumbnail width, which
    // re-renders only when it changes (`measureOnly`: says so and doesn't).
    function fitGrid(measureOnly) {
        const grid = $('#pkGrid');
        if (!grid) return false;
        grid.style.setProperty('--tile', ui.tile + 'px');
        grid.classList.toggle('pk-gsmall', ui.tile < 160);
        grid.classList.toggle('pk-gtiny', ui.tile < 150);
        widenTabs();
        placePanel();
        const tracks = gridLayout();
        if (!tracks) return false;
        const out = $('#pkTileOut');
        const words = tracks.cols + ' a row';
        out.textContent = words;
        $('#pkTile').setAttribute('aria-valuetext', words);
        const want = gridThumbWidth(tracks.width, window.devicePixelRatio);
        if (want === ui.thumbW) return false;
        ui.thumbW = want;
        if (!measureOnly) render();
        return true;
    }
    const HOWTO = {
        list: $('#pkMain .pk-howto') ? $('#pkMain .pk-howto').textContent : '',
        grid: 'Click a tile to preview it. Drag a tile or a folded section to move it, or use the \u2026 menu. Drop files anywhere in the grid. Ctrl- or Shift-click, or tick the boxes, to select several.',
    };
    function renderViewControls() {
        const grid = ui.view === 'grid';
        $('#pkViewList').setAttribute('aria-pressed', String(!grid));
        $('#pkViewGrid').setAttribute('aria-pressed', String(grid));
        $('#pkZoom').hidden = !grid;
        // The grid works with files; page work has the pages panel.
        $('#pkAllPages').hidden = grid;
        $('#pkTile').value = String(ui.tile);
        const howto = $('#pkMain .pk-howto');
        if (howto) howto.textContent = HOWTO[ui.view];
    }
    // The selection never holds what the current view doesn't draw: after
    // a view switch, drop every key with no element in the list.
    function pruneHidden() {
        let dropped = false;
        Array.from(ui.sel).forEach(k => {
            if (list.querySelector('[data-key="' + k + '"]')) return;
            ui.sel.delete(k);
            dropped = true;
            if (ui.anchor === k) ui.anchor = null;
        });
        if (ui.anchor && !ui.sel.has(ui.anchor) && !list.querySelector('[data-key="' + ui.anchor + '"]')) ui.anchor = null;
        if (!ui.sel.size) ui.selecting = false;
        return dropped;
    }
    function setView(view) {
        if (view === ui.view) return;
        ui.view = view;
        ui.panel = null;
        writeStore(VIEW_KEY, view);
        render();
        if (pruneHidden()) render();
        say(view === 'grid' ? 'Showing the grid.' : 'Showing the list.');
    }

    function render() {
        $('#pkResult').hidden = !resultShown(ui.result, S.packet);
        const active = document.activeElement;
        const keepFocus = ui.focusKey || (active && list.contains(active) && active.dataset.fkey) || null;
        // A section name being typed survives a render (a stage finishing).
        const typing = active && list.contains(active) && active.classList.contains('pk-sec-name')
            ? { fkey: active.dataset.fkey, value: active.value, start: active.selectionStart, end: active.selectionEnd } : null;
        ui.focusKey = null;
        clearSortableSelection();

        const cnt = counts();
        const plan = PM.pagePlan(S.packet, cnt);
        const nums = numbersFor(plan);
        const order = PM.itemOrder(S.packet);
        const showSections = S.packet.sections.length > 1;
        const fileCount = order.length;
        let filePos = 0;

        app.classList.toggle('pk-selecting', ui.selecting || ui.sel.size > 0);
        $('#pkEmpty').hidden = order.length > 0;
        $('#pkWork').hidden = order.length === 0;

        const sectionCount = S.packet.sections.length;
        if (ui.panel && !panelFile()) dropPanel();
        app.classList.toggle('pk-gridview', ui.view === 'grid');
        if (ui.view === 'grid') list.innerHTML = gridHtml(plan, nums, cnt, order);
        else list.innerHTML = (S.packet.cover ? flagCardHtml('cover', null, plan, nums) : '')
            + (S.packet.options.contents ? flagCardHtml('contents', null, plan, nums) : '')
            + S.packet.sections.map((section, n) => {
                const entries = order.filter(e => e.section === section);
                const collapsed = showSections && ui.collapsed.has(section.id);
                const cards = entries.map(e => cardHtml(e, ++filePos, fileCount, plan, cnt, nums));
                const heading = showSections
                    ? sectionHeadHtml(section, entries.length, collapsed, plan, n + 1, sectionCount) : '';
                const name = showSections ? PM.sectionName(section) : 'Packet';
                const body = collapsed ? '' : (section.divider ? flagCardHtml('divider', section, plan, nums) : '')
                    + '<button type="button" class="pk-plus pk-plus-top" data-act="plus" data-section="' + section.id + '" data-index="0" data-fkey="s:' + section.id + ':plus" aria-haspopup="menu" aria-label="Insert at the start' + (showSections ? ' of ' + escapeHtml(name) : ' of the packet') + '">+</button>'
                    + '<div class="pk-items" data-section="' + section.id + '">' + cards.join('') + '</div>';
                return '<section class="pk-section' + (collapsed ? ' pk-collapsed' : '') + '" data-section="' + section.id + '" aria-label="' + escapeHtml(name) + '">'
                    + heading + body + '</section>';
            }).join('');

        renderOutline(plan, order);
        renderFooter(plan);
        renderBulk();
        renderPaperNote();
        $('#pkUndo').disabled = !S.past.length;
        $('#pkRedo').disabled = !S.future.length;
        $('#pkClear').disabled = !order.length;
        $('#pkAllPages').setAttribute('aria-pressed', String(ui.allPages));
        renderViewControls();

        // The first measure of a new grid may pick the other image size.
        if (ui.view === 'grid' && fitGrid(true)) list.innerHTML = gridHtml(plan, nums, cnt, order);
        placePanel();
        loadImages(list);
        bindSortables();
        if (keepFocus) {
            const el = list.querySelector('[data-fkey="' + keepFocus + '"]');
            if (el) {
                el.focus({ preventScroll: true });
                el.scrollIntoView({ block: 'nearest', behavior: reduceMotion ? 'auto' : 'smooth' });
                if (typing && typing.fkey === keepFocus) {
                    el.value = typing.value;
                    el.setSelectionRange(typing.start, typing.end);
                }
            }
        }
        if (ui.flashKey) {
            const el = list.querySelector('[data-key="' + ui.flashKey + '"]');
            if (el) {
                el.classList.add('pk-flash');
                el.scrollIntoView({ block: 'nearest', behavior: reduceMotion ? 'auto' : 'smooth' });
            }
            ui.flashKey = null;
        }
        if (ui.preview) renderPreview();
    }

    function renderOutline(plan, order) {
        const out = [];
        const showSections = S.packet.sections.length > 1;
        const pad = plan.pages.filter(p => p.kind === 'pad').length;
        const genLine = (key, name, where) => '<li><button type="button" class="pk-o-link pk-o-gen" data-gen="' + key + '">'
            + '<span class="pk-o-name">' + escapeHtml(name) + '</span><span class="pk-o-pp">' + escapeHtml(where) + '</span></button></li>';
        const label = page => (page && page.label != null ? String(page.label) : '–');
        if (S.packet.cover) out.push(genLine('g:cover', 'Cover page', '–'));
        if (S.packet.options.contents) {
            const n = plan.pages.filter(p => p.kind === 'contents').length;
            out.push(genLine('g:contents', n > 1 ? 'Contents (' + n + ' pages)' : 'Contents', '–'));
        }
        S.packet.sections.forEach(section => {
            const entries = order.filter(e => e.section === section);
            if (showSections) {
                const info = plan.sections[section.id];
                out.push('<li><button type="button" class="pk-o-link pk-o-sec" data-sec="' + section.id + '"><span class="pk-o-name">' + escapeHtml(PM.sectionName(section)) + '</span>'
                    + '<span class="pk-o-pp">' + (info && info.label != null ? info.label : (entries.length ? '' : 'empty')) + '</span></button></li>');
            }
            if (section.divider) {
                const page = plan.pages.find(p => p.kind === 'divider' && p.section === section.id);
                if (page) out.push(genLine('g:div:' + section.id, 'Divider', label(page)));
            }
            entries.forEach(({ item }) => {
                const info = plan.items[item.id];
                const status = statusOf(item);
                const name = item.kind === 'blank' ? 'Blank page' : item.label;
                const pp = info ? (info.first === info.last ? String(info.label) : info.label + '–' + (info.label + info.last - info.first))
                    : '<span class="pk-o-wait">' + escapeHtml({ waiting: 'waiting', uploading: 'converting', failed: 'failed', expired: 'expired', stale: 'converting' }[status] || '') + '</span>';
                out.push('<li' + (showSections ? ' class="pk-o-in"' : '') + '><button type="button" class="pk-o-link" data-item="' + item.id + '"><span class="pk-o-name">' + escapeHtml(name) + '</span>'
                    + '<span class="pk-o-pp">' + pp + '</span></button></li>');
            });
        });
        if (pad) {
            out.push('<li class="pk-o-pad">' + plural(pad, 'blank page') + ' added for double-sided printing</li>');
        }
        $('#pkOutline').innerHTML = out.join('') || '<li class="pk-o-empty">Nothing yet.</li>';
    }

    function opsText() {
        if (cfg.opsLeft == null) return '';
        return plural(cfg.opsLeft, 'operation') + ' left today';
    }

    function renderFooter(plan) {
        const total = plan.total;
        $('#pkTotal').textContent = plural(total, 'page');
        $('#pkOps').textContent = opsText();
        const ready = buildReadiness(S, cfg.opsLeft);
        const build = $('#pkBuild');
        build.disabled = !ready.ok || ui.building;
        build.textContent = ui.building ? 'Building…' : 'Build packet';
        build.setAttribute('aria-busy', String(ui.building));
        const msg = $('#pkBuildMsg');
        // A refusal naming cards lasts while one of them is still marked.
        if (msg.dataset.sticky === 'items' && !ui.buildErrors.size) {
            delete msg.dataset.sticky;
            msg.className = 'pk-build-msg';
        }
        if (!ui.building && !msg.dataset.sticky) msg.textContent = ready.ok ? '' : ready.reason;
        const ops = $('#pkEmptyOps');
        if (cfg.opsLeft === 0) {
            ops.innerHTML = 'You have no operations left today, so a packet can be arranged but not built until tomorrow (UTC). '
                + (cfg.signedIn ? '<a href="/account">See your plan</a>.' : '<a href="/login">Sign in</a> or <a href="/signup">create a free account</a> for more.');
        } else {
            ops.textContent = cfg.opsLeft == null ? '' : 'You have ' + opsText() + '. Building a packet uses one; arranging is free.';
        }
    }

    function renderPaperNote() {
        const select = $('#pkPaper');
        select.value = S.packet.options.paper;
        const other = S.packet.options.paper === 'a4' ? 'letter' : 'a4';
        const impact = PM.paperImpact(S, other);
        $('#pkPaperNote').textContent = impact.files
            ? 'Switching to ' + (other === 'a4' ? 'A4' : 'Letter') + ' converts ' + plural(impact.files, 'file') + ' again'
                + (impact.edited ? '; page edits on ' + plural(impact.edited, 'card') + ' may reset.' : '.')
            : 'Converted files use this paper. PDFs keep their own pages.';
        const o = S.packet.options;
        $('#pkOptNumbers').checked = o.page_numbers;
        $('#pkOptPosition').value = o.number_position;
        $('#pkOptStart').value = o.start_number;
        $('#pkOptBookmarks').checked = o.bookmarks;
        $('#pkOptContents').checked = o.contents;
        $('#pkOptRecto').checked = o.recto_starts;
        $('#pkOptPosition').disabled = !o.page_numbers;
        $('#pkOptStart').disabled = !o.page_numbers;
    }

    // ---- Selection ----
    // The selectors that differ between the views: a file's card or tile,
    // and the opener focus lands on.
    function fileSel() {
        return ui.view === 'grid' ? '#pkGrid > .pk-gtile' : '.pk-items > .pk-card';
    }
    function openerSel() {
        return ui.view === 'grid' ? '.pk-gopen' : '.pk-open';
    }
    function viewKeys(kind) {
        return Array.from(list.querySelectorAll(kind === 'p' ? '.pk-tile' : fileSel())).map(el => el.dataset.key);
    }
    function selKind() {
        const first = ui.sel.values().next().value;
        return first ? first[0] : null;
    }
    function pruneSelection() {
        const valid = new Set(PM.itemOrder(S.packet).map(e => 'c:' + e.item.id));
        PM.pageOrder(S.packet, counts()).forEach(p => valid.add('p:' + p.item + ':' + p.index));
        Array.from(ui.sel).forEach(k => { if (!valid.has(k)) ui.sel.delete(k); });
        Array.from(ui.expanded).forEach(id => { if (!valid.has('c:' + id)) ui.expanded.delete(id); });
        if (ui.panel && !panelFile()) dropPanel();
        Array.from(ui.collapsed).forEach(id => { if (!PM.findSection(S.packet, id)) ui.collapsed.delete(id); });
        if (!ui.sel.size) ui.selecting = false;
    }
    function toggleSel(key, range) {
        if (!/^[cp]:/.test(key)) return;
        if (selKind() && selKind() !== key[0]) ui.sel.clear();
        if (range && ui.anchor && ui.anchor[0] === key[0]) {
            PM.rangeKeys(viewKeys(key[0]), ui.anchor, key).forEach(k => ui.sel.add(k));
        } else {
            if (ui.sel.has(key)) ui.sel.delete(key); else ui.sel.add(key);
            ui.anchor = key;
        }
        if (!ui.sel.size) ui.selecting = false;
        render();
        say(ui.sel.size ? plural(ui.sel.size, selKind() === 'p' ? 'page' : 'file') + ' selected.' : 'Selection cleared.');
    }
    function clearSel() {
        ui.sel.clear();
        ui.selecting = false;
        ui.anchor = null;
        render();
        say('Selection cleared.');
    }
    function selPages() {
        return Array.from(ui.sel).filter(k => k[0] === 'p').map(k => {
            const [, item, index] = k.split(':');
            return { item, index: Number(index) };
        });
    }
    function selItems() {
        return Array.from(ui.sel).filter(k => k[0] === 'c').map(k => k.slice(2));
    }
    function renderBulk() {
        const bar = $('#pkBulk');
        const n = ui.sel.size;
        bar.hidden = !n && !ui.selecting;
        $('#pkBulkCount').textContent = n ? plural(n, selKind() === 'p' ? 'page' : 'file') + ' selected' : 'Tap items to select';
        bar.querySelectorAll('[data-bulk]').forEach(b => { if (b.dataset.bulk !== 'done') b.disabled = !n; });
        $('#pkBulkSection').hidden = S.packet.sections.length < 2;
    }

    // ---- Moves ----
    function keyFor(page) {
        return 'p:' + page.item + ':' + page.index;
    }
    function describeItem(id) {
        const found = PM.findItem(S.packet, id);
        return found ? (found.item.kind === 'blank' ? 'Blank page' : found.item.label) : 'item';
    }
    function itemPosition(id) {
        const order = PM.itemOrder(S.packet);
        return 'position ' + (order.findIndex(e => e.item.id === id) + 1) + ' of ' + order.length;
    }
    // Move whole items; focus follows the first one.
    function moveItemsTo(ids, dest, live) {
        const next = PM.moveItems(S.packet, ids, dest);
        if (next === S.packet) return false;
        showItemSection(next, ids[0]);
        const was = PM.findItem(S.packet, ids[0]);
        const now = PM.findItem(next, ids[0]);
        // A move that changes the first file's section names the section.
        const inSec = next.sections.length > 1 && was && now && was.section.id !== now.section.id ? ', in ' + PM.sectionName(now.section) : '';
        const text = (ids.length === 1 ? 'Moved ' + describeItem(ids[0]) : 'Moved ' + plural(ids.length, 'file'));
        // Set before the render that uses them, so no stale focus target
        // is left for a later render to jump to.
        ui.focusKey = 'c:' + ids[0] + (live ? ':handle' : ':menu');
        ui.flashKey = 'c:' + ids[0];
        if (live) { S = PM.replacePacket(S, next); render(); } else change(next);
        say(text + ' to ' + itemPosition(ids[0]) + inSec + '.', !!live);
        return true;
    }
    // A whole section to place `to`, as the section menu moves it: one undo
    // step, or a live step while it is held.
    function moveSectionTo(sectionId, to, live) {
        const found = PM.findSection(S.packet, sectionId);
        const next = found ? PM.moveSection(S.packet, sectionId, to) : S.packet;
        if (next === S.packet) return false;
        ui.focusKey = live ? 'f:' + sectionId + ':handle' : 's:' + sectionId + ':menu';
        if (live) { S = PM.replacePacket(S, next); render(); } else change(next);
        say('Moved section ' + PM.sectionName(found.section) + ' to position ' + (to + 1) + ' of ' + S.packet.sections.length + '.', !!live);
        return true;
    }
    function movePagesTo(targets, dest, live, focusPart) {
        const first = PM.movedFirstIndex(S.packet, S.table, targets, dest);
        const label = targets.length === 1 ? 'page ' + pageLabel(targets[0]) : plural(targets.length, 'page');
        const next = PM.movePages(S.packet, S.table, targets, dest);
        if (next === S.packet) return false;
        if (live) S = PM.replacePacket(S, next); else change(next);
        const order = PM.pageOrder(S.packet, counts());
        const landed = order[first];
        if (landed) {
            showItemSection(S.packet, landed.item);
            if (ui.view === 'grid') ui.panel = landed.item; else ui.expanded.add(landed.item);
            ui.focusKey = keyFor(landed) + ':' + (focusPart || 'menu');
            ui.flashKey = keyFor(landed);
        }
        ui.sel.clear();
        render();
        say('Moved ' + label + ' to position ' + (first + 1) + ' of ' + order.length + '.', !!live);
        return true;
    }
    // A move into a collapsed section opens it, so focus can follow the item.
    function showItemSection(packet, itemId) {
        const found = PM.findItem(packet, itemId);
        if (found) openSection(found.section.id);
    }
    function pageLabel(page) {
        const found = PM.findItem(S.packet, page.item);
        if (!found) return '';
        if (found.item.kind === 'blank') return 'blank page';
        const ref = PM.itemRefs(found.item, counts())[page.index];
        return ref ? (ref.src + 1) + ' of ' + found.item.label : '';
    }
    function stepMove(key, where, live) {
        if (key[0] === 'f') {
            const id = key.slice(2);
            const found = PM.findSection(S.packet, id);
            if (!found) return null;
            const last = S.packet.sections.length - 1;
            const to = where === 'start' ? 0 : where === 'end' ? last : found.s + (where === 'earlier' ? -1 : 1);
            if (to < 0 || to > last || to === found.s) {
                say('Section ' + PM.sectionName(found.section) + ' is already ' + (where === 'start' || where === 'earlier' ? 'first.' : 'last.'), !!live);
                return null;
            }
            moveSectionTo(id, to, live);
            return key;
        }
        if (key[0] === 'c') {
            const id = key.slice(2);
            const dest = PM.itemStepDest(S.packet, id, where);
            if (!dest) { say(describeItem(id) + ' is already at the ' + (where === 'start' || where === 'earlier' ? 'start.' : 'end.'), !!live); return null; }
            moveItemsTo([id], dest, live);
            return key;
        }
        const [, item, index] = key.split(':');
        const page = { item, index: Number(index) };
        const dest = PM.pageStepDest(S.packet, S.table, page, where);
        if (!dest) { say('Page ' + pageLabel(page) + " can't move " + (where === 'earlier' || where === 'start' ? 'earlier.' : 'later.'), !!live); return null; }
        const first = PM.movedFirstIndex(S.packet, S.table, [page], dest);
        movePagesTo([page], dest, live, live ? 'handle' : 'menu');
        const landed = PM.pageOrder(S.packet, counts())[first];
        return landed ? keyFor(landed) : null;
    }

    // ---- Menus: "+" insert and Move ----
    const menu = $('#pkMenu');
    let menuOpener = null;
    let menuTarget = null;
    function openMenu(opener, entries, label) {
        menuOpener = opener;
        menu.setAttribute('aria-label', label);
        menu.innerHTML = entries.map(e => '<button type="button" role="menuitem" data-menu="' + e.id + '"' + (e.disabled ? ' aria-disabled="true"' : '') + '>'
            + escapeHtml(e.text) + (e.note ? '<small>' + escapeHtml(e.note) + '</small>' : '') + '</button>').join('');
        menu.hidden = false;
        const r = opener.getBoundingClientRect();
        const w = menu.offsetWidth;
        const h = menu.offsetHeight;
        menu.style.left = Math.max(8, Math.min(innerWidth - w - 8, r.left + r.width / 2 - w / 2)) + 'px';
        menu.style.top = (r.bottom + h + 8 > innerHeight ? Math.max(8, r.top - h - 6) : r.bottom + 6) + 'px';
        opener.setAttribute('aria-expanded', 'true');
        const first = menu.querySelector('[data-menu]:not([aria-disabled])');
        if (first) first.focus();
    }
    function closeMenu(returnFocus) {
        if (menu.hidden) return;
        menu.hidden = true;
        if (menuOpener) {
            menuOpener.setAttribute('aria-expanded', 'false');
            // A render while the menu was open may have replaced its opener.
            const opener = document.contains(menuOpener) ? menuOpener
                : menuOpener.dataset.fkey && list.querySelector('[data-fkey="' + menuOpener.dataset.fkey + '"]');
            if (returnFocus && opener) opener.focus();
        }
    }
    menu.addEventListener('keydown', e => {
        const items = Array.from(menu.querySelectorAll('[data-menu]:not([aria-disabled])'));
        const i = items.indexOf(document.activeElement);
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeMenu(true); }
        else if (e.key === 'ArrowDown') { e.preventDefault(); items[(i + 1) % items.length].focus(); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
        else if (e.key === 'Home') { e.preventDefault(); items[0].focus(); }
        else if (e.key === 'End') { e.preventDefault(); items[items.length - 1].focus(); }
        else if (e.key === 'Tab') closeMenu(false);
    });
    document.addEventListener('click', e => {
        if (!menu.hidden && !menu.contains(e.target) && e.target !== menuOpener) closeMenu(false);
    });
    function plusMenu(opener) {
        menuTarget = { kind: 'plus', slot: { section: opener.dataset.section, index: Number(opener.dataset.index) } };
        openMenu(opener, plusEntries(S.packet, opener.dataset.section), 'Insert here');
    }
    function fileCard(key) {
        const found = key[0] === 'c' ? PM.findItem(S.packet, key.slice(2)) : null;
        return !!found && found.item.kind === 'file';
    }
    function moveMenu(opener, key) {
        menuTarget = { kind: 'move', key };
        const name = key[0] === 'c' ? describeItem(key.slice(2)) : 'page ' + pageLabel({ item: key.split(':')[1], index: Number(key.split(':')[2]) });
        openMenu(opener, [
            { id: 'start', text: 'Move to start' },
            { id: 'earlier', text: 'Earlier' },
            { id: 'later', text: 'Later' },
            { id: 'end', text: 'Move to end' },
            { id: 'position', text: 'Move to position…' },
        ].concat(S.packet.sections.length > 1 ? [{ id: 'tosection', text: 'Move to section…' }] : [])
            .concat(fileCard(key) ? [{ id: 'rename', text: 'Rename…', note: 'Its name in the contents and bookmarks' }] : [])
            .concat(gridMenuExtras(key)), 'Move ' + name);
    }
    // In grid view a tile's … menu also holds Show pages when the tile is
    // too small for its button, and the status actions of a file that
    // isn't ready.
    function gridMenuExtras(key) {
        const grid = ui.view === 'grid' ? $('#pkGrid') : null;
        const found = grid && key[0] === 'c' ? PM.findItem(S.packet, key.slice(2)) : null;
        if (!found) return [];
        const out = [];
        if (grid.classList.contains('pk-gtiny') && grid.querySelector('[data-key="' + key + '"] .pk-gshow')) {
            out.push({ id: 'act:expand', text: ui.panel === found.item.id ? 'Hide pages' : 'Show pages' });
        }
        const status = statusOf(found.item);
        statusActs(found.item, status, ui.buildErrors.get(found.item.id), rowOf(found.item))
            .forEach(a => out.push({ id: 'act:' + a, text: { retry: 'Retry', readd: 'Re-add', remove: 'Remove' }[a] }));
        return out;
    }
    // The sections to move `keys` (cards or pages) to: each goes to the end
    // of the section chosen. Cards already all in a section can't go there.
    function sectionChooser(opener, keys) {
        menuTarget = { kind: 'tosection', keys };
        const cards = keys[0][0] === 'c';
        const homes = new Set(keys.map(k => {
            const found = PM.findItem(S.packet, cards ? k.slice(2) : k.split(':')[1]);
            return found ? found.section.id : null;
        }));
        openMenu(opener, S.packet.sections.map(sec => ({
            id: 'sec:' + sec.id, text: PM.sectionName(sec),
            note: homes.has(sec.id) && homes.size === 1 ? (cards ? 'Already here' : 'To the end of this section') : '',
            disabled: cards && homes.size === 1 && homes.has(sec.id),
        })), 'Move to section');
    }
    function moveToSection(keys, sectionId) {
        const found = PM.findSection(S.packet, sectionId);
        if (!found || !keys.length) return;
        const name = PM.sectionName(found.section);
        openSection(sectionId);
        if (keys[0][0] === 'c') {
            const ids = keys.map(k => k.slice(2));
            ui.sel.clear();
            if (moveItemsTo(ids, { section: sectionId, index: null }, false)) {
                say('Moved ' + (ids.length === 1 ? describeItem(ids[0]) : plural(ids.length, 'file')) + ' to the end of ' + name + '.');
            }
            return;
        }
        const targets = keys.map(k => ({ item: k.split(':')[1], index: Number(k.split(':')[2]) }));
        if (movePagesTo(targets, { section: sectionId, index: null }, false)) {
            say('Moved ' + plural(targets.length, 'page') + ' to the end of ' + name + '.');
        }
    }
    function sectionMenu(opener, sectionId) {
        const found = PM.findSection(S.packet, sectionId);
        if (!found) return;
        const n = S.packet.sections.length;
        const into = found.s > 0 ? S.packet.sections[found.s - 1] : S.packet.sections[1];
        menuTarget = { kind: 'section', section: sectionId };
        openMenu(opener, [
            { id: 'rename', text: 'Rename' },
            { id: 'up', text: 'Move section up', disabled: found.s === 0 },
            { id: 'down', text: 'Move section down', disabled: found.s === n - 1 },
            found.section.divider
                ? { id: 'nodivider', text: 'Remove divider page' }
                : { id: 'divider', text: 'Add divider page', note: 'Its title, large and centred' },
        ].concat(ui.view === 'grid' ? [{ id: 'insertstart', text: 'Insert at the start…' }] : []).concat([
            { id: 'delete', text: 'Delete section', note: 'Its contents move to ' + PM.sectionName(into) },
        ]), 'Section ' + PM.sectionName(found.section));
    }
    function sectionAction(sectionId, choice) {
        const found = PM.findSection(S.packet, sectionId);
        if (!found) return;
        const name = PM.sectionName(found.section);
        if (choice === 'rename' && ui.view === 'grid') {
            openSectionRename(sectionId, list.querySelector('[data-fkey="s:' + sectionId + ':menu"]'));
            return;
        }
        if (choice === 'insertstart') {
            const opener = list.querySelector('[data-fkey="s:' + sectionId + ':menu"]');
            menuTarget = { kind: 'plus', slot: { section: sectionId, index: 0 } };
            if (opener) openMenu(opener, plusEntries(S.packet, sectionId), 'Insert at the start of ' + name);
            return;
        }
        if (choice === 'rename') {
            const input = list.querySelector('[data-fkey="s:' + sectionId + ':name"]');
            if (input) { input.focus(); input.select(); }
            return;
        }
        if (choice === 'up' || choice === 'down') {
            const to = found.s + (choice === 'up' ? -1 : 1);
            ui.focusKey = 's:' + sectionId + ':menu';
            if (change(PM.moveSection(S.packet, sectionId, to))) {
                say('Moved section ' + name + ' to position ' + (to + 1) + ' of ' + S.packet.sections.length + '.');
            } else {
                ui.focusKey = null;
            }
            return;
        }
        if (choice === 'divider' || choice === 'nodivider') {
            const on = choice === 'divider';
            ui.focusKey = on ? 'g:div:' + sectionId + ':open' : 's:' + sectionId + ':menu';
            openSection(sectionId);
            change(PM.setDivider(S.packet, sectionId, on), on ? 'Divider page added to ' + name + '.' : null);
            if (!on) showToast('Removed the divider page of ' + name + '.', true);
            return;
        }
        if (choice === 'delete') {
            const into = found.s > 0 ? S.packet.sections[found.s - 1] : S.packet.sections[1];
            const count = found.section.items.length;
            const next = PM.deleteSection(S.packet, sectionId);
            if (next === S.packet) return;
            // render() consumes ui.focusKey, so keep the target here.
            const target = sectionDeleteFocus(next, S.packet, sectionId);
            ui.focusKey = target;
            openSection(into.id);
            change(next);
            if (!target) focusFirstCard();
            showToast('Deleted section ' + name + (count ? '. Its ' + plural(count, 'item') + ' moved to ' + PM.sectionName(into) + '.' : '.'), true);
        }
    }
    function focusFirstCard() {
        const el = list.querySelector(openerSel()) || $('#pkAddFiles');
        if (el && !$('#pkWork').hidden) el.focus();
        else $('#pkEmptyAdd').focus();
    }
    menu.addEventListener('click', e => {
        const b = e.target.closest('[data-menu]');
        if (!b || b.getAttribute('aria-disabled')) return;
        e.stopPropagation();
        const choice = b.dataset.menu;
        const target = menuTarget;
        const opener = menuOpener;
        closeMenu(false);
        if (target.kind === 'plus') {
            const section = target.slot.section;
            if (choice === 'files') { pickFiles(target.slot); return; }
            if (choice === 'cover') { openCoverForm(opener); return; }
            if (choice === 'divider') {
                ui.focusKey = 'g:div:' + section + ':open';
                change(PM.setDivider(S.packet, section, true), 'Divider page added to ' + PM.sectionName(PM.findSection(S.packet, section).section) + '.');
                return;
            }
            if (choice === 'dividers') {
                ui.focusKey = opener.dataset.fkey;
                const before = S.packet.sections.filter(sec => !sec.divider).length;
                change(PM.addDividers(S.packet), 'Divider pages added to ' + plural(before, 'section') + '.');
                return;
            }
            const before = S.packet;
            const next = PM.insertGenerated(S.packet, choice, target.slot);
            const ids = PM.newItemIds(before, next);
            if (ids.length) ui.focusKey = 'c:' + ids[0] + ':open';
            change(next, 'Blank page inserted.');
            return;
        }
        if (target.kind === 'section') { sectionAction(target.section, choice); return; }
        if (target.kind === 'tosection') {
            ui.focusKey = null;
            moveToSection(target.keys, choice.slice(4));
            if (!list.contains(document.activeElement) && opener && document.contains(opener)) opener.focus();
            return;
        }
        if (choice === 'position') { openMoveDialog(target.key ? [target.key] : null, opener); return; }
        if (choice === 'tosection') { sectionChooser(opener, [target.key]); return; }
        if (choice === 'rename') { openRenameForm(target.key.slice(2), opener); return; }
        if (choice === 'act:expand') { showPagesToggle(target.key.slice(2)); return; }
        if (choice.startsWith('act:')) { itemAct(choice.slice(4), target.key.slice(2)); return; }
        stepMove(target.key, choice, false);
    });

    // ---- Move to position dialog ----
    const moveDialog = $('#pkMoveDialog');
    let moveKeys = null;
    let moveOpener = null;
    let moveDone = false;               // the move's own render placed focus
    function openMoveDialog(keys, opener) {
        moveKeys = keys || Array.from(ui.sel);
        moveOpener = opener;
        if (!moveKeys.length) return;
        const pages = moveKeys[0][0] === 'p';
        const moving = new Set(moveKeys);
        const select = $('#pkMoveTarget');
        const cnt = counts();
        const plan = PM.pagePlan(S.packet, cnt);
        let options = [];
        if (pages) {
            PM.pageOrder(S.packet, cnt).forEach(p => {
                const key = keyFor(p);
                if (moving.has(key)) return;
                const phys = plan.pages.find(x => x.item === p.item && x.index === p.index);
                options.push('<option value="' + key + '">' + (phys && phys.label != null ? 'Page ' + phys.label + ' · ' : '') + escapeHtml(pageLabel(p) || '') + '</option>');
            });
        } else {
            options = PM.itemOrder(S.packet).filter(e => !moving.has('c:' + e.item.id)).map((e, n) =>
                '<option value="c:' + e.item.id + '">' + (n + 1) + '. ' + escapeHtml(e.item.kind === 'blank' ? 'Blank page' : e.item.label) + '</option>');
        }
        $('#pkMoveTitle').textContent = 'Move ' + (moveKeys.length === 1
            ? (pages ? 'page ' + pageLabel({ item: moveKeys[0].split(':')[1], index: Number(moveKeys[0].split(':')[2]) }) : describeItem(moveKeys[0].slice(2)))
            : plural(moveKeys.length, pages ? 'page' : 'file'));
        if (!options.length) { say('There is nowhere else to move it.'); return; }
        select.innerHTML = options.join('');
        moveDialog.showModal();
        $('#pkMoveWhere').focus();
    }
    $('#pkMoveForm').addEventListener('submit', e => {
        e.preventDefault();
        const after = $('#pkMoveWhere').value === 'after';
        const target = $('#pkMoveTarget').value;
        moveDialog.close();
        if (moveKeys[0][0] === 'c') {
            const ids = moveKeys.map(k => k.slice(2));
            const dest = PM.itemDestNear(S.packet, ids, target.slice(2), after);
            if (dest) { ui.sel.clear(); moveDone = moveItemsTo(ids, dest, false); }
        } else {
            const targets = moveKeys.map(k => ({ item: k.split(':')[1], index: Number(k.split(':')[2]) }));
            const [, item, index] = target.split(':');
            const dest = PM.pageDestNear(S.packet, S.table, targets, { item, index: Number(index) }, after);
            if (dest) moveDone = movePagesTo(targets, dest, false);
        }
    });
    $('#pkMoveCancel').addEventListener('click', () => moveDialog.close());
    moveDialog.addEventListener('close', () => {
        // After a move, focus is already on the moved item. Otherwise it
        // goes back to whatever opened the dialog, if that still exists.
        if (moveDone) { moveDone = false; return; }
        if (moveOpener && document.contains(moveOpener)) moveOpener.focus();
    });

    // ---- Canvas clicks ----
    let suppressClick = false;
    list.addEventListener('click', e => {
        const control = e.target.closest('[data-act]');
        if (!control || !list.contains(control)) return;
        if (suppressClick) { suppressClick = false; e.preventDefault(); return; }
        const act = control.dataset.act;
        const holder = control.closest('[data-key]');
        const key = holder ? holder.dataset.key : null;
        const itemId = holder ? holder.dataset.item : null;
        e.stopPropagation();
        const sectionEl = control.closest('[data-section]');
        if (act === 'plus') { plusMenu(control); return; }
        if (act === 'addend') { pickFiles(null); return; }
        if (act === 'menu') { moveMenu(control, key); return; }
        if (act === 'secmenu') { sectionMenu(control, sectionEl.dataset.section); return; }
        if (act === 'collapse') { toggleSection(sectionEl.dataset.section); return; }
        if (act === 'collapseall' || act === 'expandall') { foldAll(act === 'collapseall'); return; }
        if (act === 'genremove') { removeGenerated(key); return; }
        if (act === 'open' && key && key[0] === 'g') { openGenForm(key, control); return; }
        if (act === 'open') {
            if (e.shiftKey) { toggleSel(key, true); return; }
            if (e.ctrlKey || e.metaKey || ui.selecting) { toggleSel(key, false); return; }
            if (key[0] === 'c') openPreviewAtItem(itemId, control);
            else openPreviewAtPage({ item: itemId, index: Number(holder.dataset.index) }, control);
            return;
        }
        if (act === 'expand') { showPagesToggle(itemId); return; }
        if (act === 'panelclose') { closePanel(false); return; }
        itemAct(act, itemId);
    });
    // Show pages: the list expands the card; the grid opens its panel.
    function showPagesToggle(itemId) {
        if (ui.view === 'grid') {
            if (ui.panel === itemId) { closePanel(false); return; }
            if (ui.panel) dropPanel();
            ui.panel = itemId;
            ui.focusKey = 'c:' + itemId + ':expand';
            render();
            const panel = $('#pkPanel');
            if (panel) panel.scrollIntoView({ block: 'nearest', behavior: reduceMotion ? 'auto' : 'smooth' });
            return;
        } else if (ui.expanded.has(itemId)) ui.expanded.delete(itemId);
        else ui.expanded.add(itemId);
        ui.focusKey = 'c:' + itemId + ':expand';
        render();
    }
    // Remove, Retry and Re-add, from a card or tile button or a … menu.
    function itemAct(act, itemId) {
        if (act === 'remove') {
            const name = describeItem(itemId);
            change(PM.removeItems(S.packet, [itemId]));
            showToast('Removed ' + name + '.', true);
            focusNear(itemId);
            return;
        }
        if (act === 'retry') {
            const found = PM.findItem(S.packet, itemId);
            if (found) {
                update(s => Object.assign({}, s, { table: PM.setRow(s.table, found.item.hash, { status: 'waiting', reason: '', message: '' }) }));
                stager.forget(found.item.hash);
                enqueue(found.item.hash);
            }
            return;
        }
        if (act === 'readd') { pickFiles(null, itemId); }
    }
    list.addEventListener('change', e => {
        if (e.target.classList.contains('pk-sec-name')) { commitRename(e.target); return; }
        if (!e.target.classList.contains('pk-check')) return;
        const holder = e.target.closest('[data-key]');
        const key = holder.dataset.key;
        ui.focusKey = key + ':check';
        toggleSel(key, false);
    });
    // ---- Sections: collapse, rename ----
    function toggleSection(sectionId) {
        const found = PM.findSection(S.packet, sectionId);
        if (!found) return;
        const hide = !ui.collapsed.has(sectionId);
        if (hide) {
            ui.collapsed.add(sectionId);
            // Hidden items leave the selection, so a bulk action never acts
            // on what can't be seen.
            const ids = new Set(found.section.items.map(item => item.id));
            Array.from(ui.sel).forEach(k => { if (ids.has(k.split(':')[1])) ui.sel.delete(k); });
        } else {
            ui.collapsed.delete(sectionId);
        }
        scheduleDraft();
        ui.focusKey = 's:' + sectionId + ':collapse';
        render();
        if (ui.view === 'grid') say((hide ? 'Collapsed ' : 'Expanded ') + PM.sectionName(found.section) + '.');
        else say((hide ? 'Hid the contents of ' : 'Showing the contents of ') + PM.sectionName(found.section) + '.');
    }
    // A section drawn folded: the grid and the list show no section, and
    // fold none, while the packet has one.
    function isFolded(sectionId) {
        return S.packet.sections.length > 1 && ui.collapsed.has(sectionId);
    }
    // Collapse all folds every section and its items leave the selection;
    // Expand all opens every one. Focus stays on the button, which is only
    // marked disabled (aria-disabled) so it keeps focus.
    function foldAll(fold) {
        const ids = S.packet.sections.map(sec => sec.id);
        if (fold ? ids.every(id => ui.collapsed.has(id)) : !ids.some(id => ui.collapsed.has(id))) return;
        if (fold) {
            ids.forEach(id => ui.collapsed.add(id));
            ui.sel.clear();
            ui.anchor = null;
            ui.selecting = false;
        } else {
            ui.collapsed.clear();
        }
        scheduleDraft();
        ui.focusKey = fold ? 'g:collapseall' : 'g:expandall';
        render();
        say(fold ? 'Collapsed every section.' : 'Expanded every section.');
    }
    // A rename is one undo step. Enter applies it at once. A rename that
    // lands on a blur waits until focus has moved, so the re-render keeps
    // focus where Tab took it; after a click it waits for the click, so the
    // click still reaches the control it was aimed at.
    // Undo and Redo flush a waiting rename first, so a click on Undo undoes
    // the rename and not the step before it.
    let pointerDown = false;
    let afterPointer = false;
    document.addEventListener('pointerdown', () => { pointerDown = true; }, true);
    const pointerDone = () => {
        pointerDown = false;
        if (afterPointer) { afterPointer = false; setTimeout(pendingRename.flush, 0); }
    };
    document.addEventListener('pointerup', pointerDone, true);
    document.addEventListener('pointercancel', pointerDone, true);
    function commitRename(input, now) {
        const sectionId = input.closest('.pk-section').dataset.section;
        const value = input.value;
        const apply = () => {
            const next = PM.renameSection(S.packet, sectionId, value);
            if (next === S.packet) return;
            change(next, 'Section renamed to ' + PM.sectionName(PM.findSection(next, sectionId).section) + '.');
        };
        if (now) { pendingRename.flush(); apply(); return; }
        pendingRename.set(apply);
        if (pointerDown) afterPointer = true;
        else setTimeout(pendingRename.flush, 0);
    }
    function removeGenerated(key) {
        if (key === 'g:contents') {
            // Focus goes to the first file card, as after removing a card.
            const card = list.querySelector(fileSel());
            if (card) ui.focusKey = card.dataset.key + ':open';
            change(PM.setOption(S.packet, 'contents', false));
            showToast('Removed the contents page.', true);
            if (!card) focusFirstCard();
            return;
        }
        if (key === 'g:cover') {
            change(PM.removeCover(S.packet));
            showToast('Removed the cover page.', true);
            focusFirstCard();
            return;
        }
        const sectionId = key.slice('g:div:'.length);
        const found = PM.findSection(S.packet, sectionId);
        if (!found) return;
        // The list's insert button at the section's start; the grid has
        // none, so its tab menu, which moves to the section's next tile.
        ui.focusKey = 's:' + sectionId + (ui.view === 'grid' ? ':menu' : ':plus');
        change(PM.setDivider(S.packet, sectionId, false));
        showToast('Removed the divider page of ' + PM.sectionName(found.section) + '.', true);
    }

    function focusNear(removedId) {
        // A file card: the cover card is not one, and it stays drawn (in the
        // hidden workspace) after the last file goes.
        const card = list.querySelector(fileSel());
        if (card) ui.focusKey = card.dataset.key + ':open';
        render();
        if (!card) $('#pkEmptyAdd').focus();
    }

    // ---- Keyboard on the canvas: grab mode and arrow navigation ----
    list.addEventListener('keydown', e => {
        const t = e.target;
        if (t.classList.contains('pk-sec-name')) {
            // Enter keeps the name, Escape puts the old one back. Either
            // way the key stops here.
            if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); commitRename(t, true); }
            else if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                const found = PM.findSection(S.packet, t.closest('.pk-section').dataset.section);
                t.value = found ? found.section.title || '' : t.value;
                t.select();
            }
            return;
        }
        if (t.classList.contains('pk-handle')) handleKey(e, t);
        // Esc inside the pages panel closes it, and only that: the
        // selection outside it stays.
        if (e.key === 'Escape' && !e.defaultPrevented && ui.panel && !ui.grab && menu.hidden && t.closest('#pkPanel')) {
            e.preventDefault();
            e.stopPropagation();
            closePanel(false);
            return;
        }
        if (t.classList.contains('pk-handle')) return;
        if ((t.classList.contains('pk-open') || t.classList.contains('pk-tile-open') || t.classList.contains('pk-gopen') || t.classList.contains('pk-gfold-face')) && !e.ctrlKey && !e.metaKey && !e.altKey) {
            arrowNav(e, t);
        }
    });
    function handleKey(e, handle) {
        const key = handle.closest('[data-key]').dataset.key;
        if (e.key === ' ' || e.key === 'Enter') {
            e.preventDefault();
            e.stopPropagation();
            if (!ui.grab) {
                if (e.key === 'Enter') return;
                ui.grab = { key, snapshot: S.packet };
                ui.focusKey = key + ':handle';
                render();
                say('Picked up ' + grabName(key) + '. Arrow keys move it, Space drops, Escape cancels.', true);
            } else {
                const snapshot = ui.grab.snapshot;
                ui.grab = null;
                S = PM.commitFrom(S, snapshot);
                ui.focusKey = key + ':handle';
                afterChange();
                say('Dropped ' + grabName(key) + '.', true);
            }
            return;
        }
        if (!ui.grab) return;
        if (e.key === 'Escape') {
            e.preventDefault();
            e.stopPropagation();
            const snapshot = ui.grab.snapshot;
            ui.grab = null;
            S = PM.replacePacket(S, snapshot);
            ui.focusKey = null;
            render();
            say('Move cancelled.', true);
            const el = list.querySelector('[data-fkey$=":handle"]');
            if (el && !document.activeElement.closest('#pkList')) el.focus();
            return;
        }
        if (ui.view === 'grid' && ui.grab.key[0] === 'c' && (e.key === 'ArrowUp' || e.key === 'ArrowDown')) {
            e.preventDefault();
            e.stopPropagation();
            gridRowMove(ui.grab.key.slice(2), e.key === 'ArrowUp' ? -1 : 1);
            return;
        }
        const where = { ArrowUp: 'earlier', ArrowLeft: 'earlier', ArrowDown: 'later', ArrowRight: 'later', Home: 'start', End: 'end' }[e.key];
        if (!where) return;
        e.preventDefault();
        e.stopPropagation();
        const newKey = stepMove(ui.grab.key, where, true);
        if (newKey) {
            ui.grab.key = newKey;
            ui.focusKey = newKey + ':handle';
            render();
        }
    }
    // A held grid tile one row up or down, by gridRowDest over the grid as
    // drawn; each step is live, as the arrow steps are.
    function gridRowMove(id, dir) {
        const { cells, els } = gridCells(null);
        const from = els.findIndex(el => el.dataset.key === 'c:' + id);
        const tracks = gridLayout();
        const hit = from === -1 || !tracks ? null : gridRowDest(cells, from, tracks.cols, dir);
        if (!hit) { say(describeItem(id) + ' is already in the ' + (dir < 0 ? 'first' : 'last') + ' row.', true); return; }
        if (hit.open) openSection(hit.open);
        moveItemsTo([id], hit.slot, true);
    }
    function grabName(key) {
        if (key[0] === 'f') {
            const found = PM.findSection(S.packet, key.slice(2));
            return 'section ' + (found ? PM.sectionName(found.section) : '');
        }
        return key[0] === 'c' ? describeItem(key.slice(2)) : 'page ' + pageLabel({ item: key.split(':')[1], index: Number(key.split(':')[2]) });
    }
    list.addEventListener('focusout', e => {
        // Leaving a held item drops it where it is.
        if (!ui.grab || !e.target.classList.contains('pk-handle')) return;
        setTimeout(() => {
            const a = document.activeElement;
            if (ui.grab && !(a && a.classList && a.classList.contains('pk-handle') && a.closest('[data-key]').dataset.key === ui.grab.key)) {
                const snapshot = ui.grab.snapshot;
                ui.grab = null;
                S = PM.commitFrom(S, snapshot);
                afterChange();
            }
        }, 0);
    });
    function arrowNav(e, el) {
        const tile = el.classList.contains('pk-tile-open');
        // Page tiles and grid tiles sit in rows: Up and Down go by geometry.
        const rows = tile || el.classList.contains('pk-gopen') || el.classList.contains('pk-gfold-face');
        const all = Array.from(list.querySelectorAll(tile ? '.pk-tile-open' : rows ? '#pkGrid .pk-gopen, #pkGrid .pk-gfold-face' : '.pk-open'));
        const i = all.indexOf(el);
        let j = -1;
        if (e.key === 'ArrowLeft') j = i - 1;
        else if (e.key === 'ArrowRight') j = i + 1;
        else if (e.key === 'Home') j = 0;
        else if (e.key === 'End') j = all.length - 1;
        else if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
            if (!rows) j = i + (e.key === 'ArrowUp' ? -1 : 1);
            else {
                // The tile in the row above or below, nearest by x.
                const r = el.getBoundingClientRect();
                const down = e.key === 'ArrowDown';
                let best = null;
                all.forEach((other, k) => {
                    const o = other.getBoundingClientRect();
                    if (down ? o.top <= r.top + 4 : o.top >= r.top - 4) return;
                    const dy = Math.abs(o.top - r.top);
                    const dx = Math.abs(o.left - r.left);
                    if (!best || dy < best.dy - 4 || (Math.abs(dy - best.dy) <= 4 && dx < best.dx)) best = { k, dy, dx };
                });
                j = best ? best.k : -1;
            }
        } else return;
        e.preventDefault();
        e.stopPropagation();
        if (all[j]) all[j].focus();
    }

    // A press outside the pages panel closes it, unless it is on the
    // file's Show pages button or in what acts on the panel's pages: the
    // menu, a dialog, the bulk bar or the toast.
    document.addEventListener('pointerdown', e => {
        if (!ui.panel || !e.target.closest) return;
        const panel = $('#pkPanel');
        if (!panel || panel.contains(e.target)) return;
        if (e.target.closest('[data-fkey="c:' + ui.panel + ':expand"], #pkMenu, dialog[open], #pkBulk, #pkToast')) return;
        closePanel(true);
    });

    // ---- Touch: long press enters selection mode ----
    let press = null;
    list.addEventListener('pointerdown', e => {
        // A long press swallows the click that follows it. Some platforms
        // send none, so a new press clears the flag rather than eating the
        // next tap.
        suppressClick = false;
        if (e.pointerType !== 'touch') return;
        const opener = e.target.closest('.pk-open, .pk-tile-open, .pk-gopen');
        if (!opener || e.target.closest('.pk-handle') || opener.closest('.pk-card-flag, .pk-ggen, .pk-gdiv, .pk-gempty, .pk-gend')) return;
        const key = opener.closest('[data-key]').dataset.key;
        press = { x: e.clientX, y: e.clientY, timer: setTimeout(() => {
            press = null;
            ui.selecting = true;
            suppressClick = true;
            if (!ui.sel.has(key)) toggleSel(key, false); else render();
            if (navigator.vibrate) navigator.vibrate(15);
        }, LONG_PRESS_MS) };
    });
    const cancelPress = e => {
        if (!press) return;
        if (e.type === 'pointermove' && Math.hypot(e.clientX - press.x, e.clientY - press.y) < LONG_PRESS_SLOP) return;
        clearTimeout(press.timer);
        press = null;
    };
    ['pointermove', 'pointerup', 'pointercancel'].forEach(t => list.addEventListener(t, cancelPress));
    list.addEventListener('contextmenu', e => { if (e.target.closest('.pk-open, .pk-tile-open, .pk-gopen') && coarse) e.preventDefault(); });

    // ---- Bulk bar ----
    $('#pkBulk').addEventListener('click', e => {
        const b = e.target.closest('[data-bulk]');
        if (!b || b.disabled) return;
        const act = b.dataset.bulk;
        if (act === 'done') { clearSel(); return; }
        const pages = selKind() === 'p';
        const items = selItems();
        const targets = selPages();
        const n = ui.sel.size;
        if (act === 'move') { openMoveDialog(null, b); return; }
        if (act === 'tosection') { sectionChooser(b, Array.from(ui.sel)); return; }
        let next = S.packet;
        let text = '';
        if (act === 'rotl' || act === 'rotr') {
            const d = act === 'rotl' ? -90 : 90;
            next = pages ? PM.rotatePages(S.packet, S.table, targets, d) : PM.rotateItems(S.packet, S.table, items, d);
            text = 'Rotated ' + plural(n, pages ? 'page' : 'file') + (act === 'rotl' ? ' left.' : ' right.');
            change(next, text);
            return;
        }
        if (act === 'delete') {
            next = pages ? PM.deletePages(S.packet, S.table, targets) : PM.removeItems(S.packet, items);
            ui.sel.clear();
            change(next);
            showToast('Deleted ' + plural(n, pages ? 'page' : 'file') + '.', true);
            return;
        }
        if (act === 'duplicate') {
            next = pages ? PM.duplicatePages(S.packet, S.table, targets) : PM.duplicateItems(S.packet, items);
            ui.sel.clear();
            change(next, 'Duplicated ' + plural(n, pages ? 'page' : 'file') + '.');
        }
    });

    // ---- Toolbar and options ----
    $('#pkUndo').addEventListener('click', doUndo);
    $('#pkRedo').addEventListener('click', doRedo);
    $('#pkClear').addEventListener('click', () => {
        const n = PM.itemOrder(S.packet).length;
        if (change(PM.clearPacket(S.packet))) showToast('Cleared the packet (' + plural(n, 'item') + ').', true);
    });
    $('#pkAddSection').addEventListener('click', () => {
        const n = S.packet.sections.length + 1;
        const next = PM.addSection(S.packet, 'Section ' + n);
        const added = next.sections[next.sections.length - 1];
        if (ui.view === 'grid') {
            ui.focusKey = 's:' + added.id + ':menu';
            change(next, 'Added ' + added.title + '. Name it, then use Move to section on the files that belong in it.');
            openSectionRename(added.id, list.querySelector('[data-fkey="s:' + added.id + ':menu"]'));
            return;
        }
        ui.focusKey = 's:' + added.id + ':name';
        change(next, 'Added ' + added.title + '. Type its name, then use Move to section on the files that belong in it.');
        const input = list.querySelector('[data-fkey="s:' + added.id + ':name"]');
        if (input) input.select();
    });
    $('#pkViewList').addEventListener('click', () => setView('list'));
    $('#pkViewGrid').addEventListener('click', () => setView('grid'));
    $('#pkTile').addEventListener('input', e => {
        ui.tile = tileSize(e.target.value, false);
        writeStore(TILE_KEY, String(ui.tile));
        fitGrid();
    });
    window.addEventListener('resize', () => { if (ui.view === 'grid') fitGrid(); });
    $('#pkAllPages').addEventListener('click', () => {
        ui.allPages = !ui.allPages;
        ui.focusKey = null;
        render();
        say(ui.allPages ? 'Showing every page.' : 'Showing files.');
    });
    $('#pkPaper').addEventListener('change', e => {
        const paper = e.target.value;
        try { if (store) store.setItem('docist.paper', paper); } catch (err) { /* remembered for this page only */ }
        change(PM.setPaper(S.packet, paper), 'Paper set to ' + (paper === 'a4' ? 'A4' : 'Letter') + '.');
    });
    $('#pkOptNumbers').addEventListener('change', e => change(PM.setOption(S.packet, 'page_numbers', e.target.checked), e.target.checked ? 'Page numbers on.' : 'Page numbers off.'));
    $('#pkOptPosition').addEventListener('change', e => change(PM.setOption(S.packet, 'number_position', e.target.value)));
    $('#pkOptStart').addEventListener('change', e => change(PM.setOption(S.packet, 'start_number', e.target.value)));
    $('#pkOptBookmarks').addEventListener('change', e => change(PM.setOption(S.packet, 'bookmarks', e.target.checked)));
    $('#pkOptContents').addEventListener('change', e => change(PM.setOption(S.packet, 'contents', e.target.checked),
        e.target.checked ? 'Contents page added' + (S.packet.cover ? ' after the cover.' : ' at the start.') : 'Contents page removed.'));
    $('#pkOptRecto').addEventListener('change', e => change(PM.setOption(S.packet, 'recto_starts', e.target.checked),
        e.target.checked ? 'Each section now starts on a right-hand page.' : 'Sections no longer forced to right-hand pages.'));
    $('#pkOutline').addEventListener('click', e => {
        const b = e.target.closest('.pk-o-link');
        if (!b) return;
        let fkey;
        let section = b.dataset.sec || null;
        if (b.dataset.item) {
            fkey = 'c:' + b.dataset.item + ':open';
            const found = PM.findItem(S.packet, b.dataset.item);
            section = found ? found.section.id : null;
        } else if (b.dataset.gen) {
            fkey = b.dataset.gen + ':open';
            if (b.dataset.gen.startsWith('g:div:')) section = b.dataset.gen.slice('g:div:'.length);
        } else {
            fkey = 's:' + section + (ui.view === 'grid' ? ':menu' : ':name');
            section = null;
        }
        if (section && openSection(section)) render();
        const el = list.querySelector('[data-fkey="' + fkey + '"]');
        if (el) { el.focus(); el.scrollIntoView({ block: 'center', behavior: reduceMotion ? 'auto' : 'smooth' }); }
    });

    // ---- Cover and divider forms (a small form edits a generated
    // page's text; each save is one undo step) ----
    const coverDialog = $('#pkCoverDialog');
    const dividerDialog = $('#pkDividerDialog');
    let genOpenerKey = null;            // where focus goes back to on cancel
    let genFocusKey = null;             // set by a save or remove
    let dividerSection = null;
    function openGenForm(key, opener) {
        if (key === 'g:contents') openPreviewAtContents(opener);
        else if (key === 'g:cover') openCoverForm(opener);
        else openDividerForm(key.slice('g:div:'.length), opener);
    }
    // The forms say which typed characters the PDF can't print: the
    // preview draws them as boxes, as the PDF does.
    const coverInputs = ['#pkCoverTitle', '#pkCoverSubtitle', '#pkCoverDate', '#pkCoverNote'];
    function printNote(note, values) {
        const bad = PM.unprintable(values);
        note.hidden = !bad.length;
        note.textContent = bad.length
            ? "The PDF can't print " + bad.slice(0, 8).join(' ') + (bad.length > 8 ? ' …' : '')
                + '. ' + (bad.length === 1 ? 'It shows' : 'They show') + ' as ' + PM.PDF_BOX + ' on the page.'
            : '';
    }
    const coverNote = () => printNote($('#pkCoverPrint'), coverInputs.map(id => $(id).value));
    const dividerNote = () => printNote($('#pkDividerPrint'), [$('#pkDividerTitle').value]);
    coverInputs.forEach(id => $(id).addEventListener('input', coverNote));
    $('#pkDividerTitle').addEventListener('input', dividerNote);
    function openCoverForm(opener) {
        genOpenerKey = opener && opener.dataset.fkey;
        genFocusKey = null;
        const c = S.packet.cover;
        $('#pkCoverTitle').value = c ? c.title : '';
        $('#pkCoverSubtitle').value = c ? c.subtitle : '';
        $('#pkCoverDate').value = c ? c.date
            : new Date().toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric' });
        $('#pkCoverNote').value = c ? c.note : '';
        $('#pkCoverRemove').hidden = !c;
        $('#pkCoverHead').textContent = c ? 'Edit the cover page' : 'Add a cover page';
        coverNote();
        coverDialog.showModal();
        $('#pkCoverTitle').focus();
    }
    $('#pkCoverForm').addEventListener('submit', e => {
        e.preventDefault();
        const had = !!S.packet.cover;
        const next = PM.setCover(S.packet, {
            title: $('#pkCoverTitle').value, subtitle: $('#pkCoverSubtitle').value,
            date: $('#pkCoverDate').value, note: $('#pkCoverNote').value,
        });
        genFocusKey = 'g:cover:open';
        coverDialog.close();
        change(next, had ? 'Cover page updated.' : 'Cover page added. It comes first in the packet.');
    });
    $('#pkCoverRemove').addEventListener('click', () => {
        genFocusKey = '';
        coverDialog.close();
        removeGenerated('g:cover');
    });
    $('#pkCoverCancel').addEventListener('click', () => coverDialog.close());
    function openDividerForm(sectionId, opener) {
        const found = PM.findSection(S.packet, sectionId);
        if (!found) return;
        dividerSection = sectionId;
        genOpenerKey = opener && opener.dataset.fkey;
        genFocusKey = null;
        $('#pkDividerTitle').value = found.section.title || '';
        dividerNote();
        dividerDialog.showModal();
        $('#pkDividerTitle').focus();
        $('#pkDividerTitle').select();
    }
    $('#pkDividerForm').addEventListener('submit', e => {
        e.preventDefault();
        const next = PM.renameSection(S.packet, dividerSection, $('#pkDividerTitle').value);
        genFocusKey = 'g:div:' + dividerSection + ':open';
        dividerDialog.close();
        if (next !== S.packet) change(next, 'Section renamed to ' + PM.sectionName(PM.findSection(next, dividerSection).section) + '.');
    });
    $('#pkDividerRemove').addEventListener('click', () => {
        genFocusKey = '';
        dividerDialog.close();
        removeGenerated('g:div:' + dividerSection);
    });
    $('#pkDividerCancel').addEventListener('click', () => dividerDialog.close());
    // Rename a file card: its label is its line in the contents and its
    // bookmark. One undo step.
    const renameDialog = $('#pkRenameDialog');
    let renameItem = null;
    const renameNote = () => printNote($('#pkRenamePrint'), [$('#pkRenameLabel').value]);
    $('#pkRenameLabel').addEventListener('input', renameNote);
    let renamingSection = null;
    // The dialog has two forms: a file's name (required, 200 characters) and,
    // in grid view, a section's title (may be empty, 120 characters).
    function renameMode(section) {
        const input = $('#pkRenameLabel');
        input.required = !section;
        input.maxLength = section ? PM.TEXT_MAX.section : PM.TEXT_MAX.label;
        $('#pkRenameHead').textContent = section ? 'Rename section' : 'Rename';
        $('#pkRenameHint').textContent = section
            ? 'Its title on its divider page, in the contents and in the bookmarks.'
            : 'The name this file has in the contents page and the bookmarks. The file itself is unchanged.';
    }
    function openSectionRename(sectionId, opener) {
        const found = PM.findSection(S.packet, sectionId);
        if (!found) return;
        renameItem = null;
        renamingSection = sectionId;
        genOpenerKey = opener ? opener.dataset.fkey : 's:' + sectionId + ':menu';
        genFocusKey = null;
        renameMode(true);
        $('#pkRenameLabel').value = found.section.title || '';
        renameNote();
        renameDialog.showModal();
        $('#pkRenameLabel').focus();
        $('#pkRenameLabel').select();
    }
    function openRenameForm(itemId, opener) {
        const found = PM.findItem(S.packet, itemId);
        if (!found || found.item.kind !== 'file') return;
        renamingSection = null;
        renameMode(false);
        renameItem = itemId;
        genOpenerKey = opener && opener.dataset.fkey;
        genFocusKey = null;
        $('#pkRenameLabel').value = found.item.label;
        renameNote();
        renameDialog.showModal();
        $('#pkRenameLabel').focus();
        $('#pkRenameLabel').select();
    }
    $('#pkRenameForm').addEventListener('submit', e => {
        e.preventDefault();
        if (renamingSection) {
            const sectionId = renamingSection;
            const next = PM.renameSection(S.packet, sectionId, $('#pkRenameLabel').value);
            genFocusKey = 's:' + sectionId + ':menu';
            renameDialog.close();
            if (next !== S.packet) change(next, 'Renamed the section to ' + PM.sectionName(PM.findSection(next, sectionId).section) + '.');
            return;
        }
        const next = PM.setLabel(S.packet, renameItem, $('#pkRenameLabel').value);
        genFocusKey = 'c:' + renameItem + ':menu';
        renameDialog.close();
        if (next !== S.packet) change(next, 'Renamed to ' + PM.findItem(next, renameItem).item.label + '.');
    });
    $('#pkRenameCancel').addEventListener('click', () => renameDialog.close());
    [coverDialog, dividerDialog, renameDialog].forEach(d => d.addEventListener('close', () => {
        // A save focuses the page it saved; a remove has placed focus
        // already; a cancel goes back to whatever opened the form.
        const key = genFocusKey === null ? genOpenerKey : genFocusKey;
        genFocusKey = null;
        if (key === '') return;
        if (key) {
            const el = list.querySelector('[data-fkey="' + key + '"]');
            if (el) { el.focus(); return; }
        }
        focusFirstCard();
    }));

    // ---- Global keys (skip text inputs, selects and open dialogs) ----
    document.addEventListener('keydown', e => {
        const t = e.target;
        const typing = t.matches && t.matches('input[type="text"], input[type="number"], textarea, select, [contenteditable="true"]');
        const open = document.querySelector('dialog[open]');
        // Undo and redo also work in the preview, where Delete promises them.
        const inPreview = open && open.id === 'pkPreview';
        if (typing || (open && !inPreview)) return;
        const k = e.key.toLowerCase();
        if ((e.ctrlKey || e.metaKey) && (k === 'z' || k === 'y')) {
            e.preventDefault();
            if (k === 'y' || e.shiftKey) doRedo(); else doUndo();
            return;
        }
        if (inPreview) return;
        if ((e.ctrlKey || e.metaKey) && k === 'a' && !t.matches('input:not([type="checkbox"])')) {
            const kind = (t.closest && t.closest('.pk-tile')) || selKind() === 'p' ? 'p' : 'c';
            const keys = viewKeys(kind);
            if (!keys.length) return;
            e.preventDefault();
            ui.sel = new Set(keys);
            render();
            say(plural(keys.length, kind === 'p' ? 'page' : 'file') + ' selected.');
            return;
        }
        if (e.key === 'Escape' && menu.hidden && !ui.grab && (ui.sel.size || ui.selecting)) clearSel();
    });

    // ---- Preview dialog ----
    const dialog = $('#pkPreview');
    function previewSeq() {
        return PM.pagePlan(S.packet, counts()).pages;
    }
    function openPreviewAtPage(page, opener) {
        const seq = previewSeq();
        const pos = seq.findIndex(p => p.item === page.item && p.index === page.index);
        showPreview({ pos: Math.max(0, pos), item: null, opener });
    }
    function openPreviewAtContents(opener) {
        const pos = previewSeq().findIndex(p => p.kind === 'contents');
        if (pos !== -1) showPreview({ pos, item: null, opener });
    }
    function openPreviewAtItem(itemId, opener) {
        const seq = previewSeq();
        const pos = seq.findIndex(p => p.item === itemId);
        showPreview(pos === -1 ? { pos: -1, item: itemId, opener } : { pos, item: null, opener });
    }
    // The opener is kept by its focus key, not its node: any render while
    // the preview is open (an edit in it, a stage finishing) replaces the
    // canvas and detaches the node.
    function showPreview(state) {
        const opener = state.opener;
        const holder = opener && opener.closest('[data-key]');
        ui.preview = {
            pos: state.pos,
            item: state.item,
            openerKey: opener && opener.dataset.fkey,
            openerItem: holder ? holder.dataset.item : null,
            openerIndex: holder && holder.dataset.index != null ? Number(holder.dataset.index) : null,
            order: PM.itemOrder(S.packet).map(e => e.item.id),
        };
        renderPreview();
        // The toast sits in the top layer with the dialog, so its Undo stays
        // reachable while the modal makes the rest of the page inert.
        dialog.appendChild(toast);
        if (!dialog.open) dialog.showModal();
        $('#pkPvClose').focus();
    }
    function nearestPos(itemId, forward) {
        // From a card with no pages, the nearest page before or after it.
        const seq = previewSeq();
        const order = PM.itemOrder(S.packet).map(e => e.item.id);
        const at = order.indexOf(itemId);
        if (forward) {
            for (let k = at + 1; k < order.length; k++) { const p = seq.findIndex(x => x.item === order[k]); if (p !== -1) return p; }
            return -1;
        }
        for (let k = at - 1; k >= 0; k--) {
            let last = -1;
            seq.forEach((x, j) => { if (x.item === order[k]) last = j; });
            if (last !== -1) return last;
        }
        return -1;
    }
    function renderPreview() {
        const pv = ui.preview;
        const seq = previewSeq();
        const page = $('#pkPvPage');
        const title = $('#pkPvTitle');
        const sub = $('#pkPvSub');
        const actions = ['#pkPvRotL', '#pkPvRotR', '#pkPvDel', '#pkPvMove'].map(s => $(s));
        if (pv.item && !PM.findItem(S.packet, pv.item)) { pv.item = null; pv.pos = Math.min(pv.pos, seq.length - 1); }
        if (pv.item) {
            const found = PM.findItem(S.packet, pv.item);
            const row = S.table[found.item.hash];
            const status = statusOf(found.item);
            title.textContent = found.item.label;
            sub.textContent = 'Not ready';
            page.innerHTML = '<div class="pk-pv-status"><p>' + escapeHtml(statusText(status, row, S.packet.options.paper, files.has(found.item.hash)) || 'Not ready yet.') + '</p></div>';
            actions.forEach(b => { b.disabled = true; });
            $('#pkPvPrev').disabled = nearestPos(pv.item, false) === -1;
            $('#pkPvNext').disabled = nearestPos(pv.item, true) === -1;
            return;
        }
        if (!seq.length) { closePreview(); return; }
        pv.pos = Math.max(0, Math.min(pv.pos, seq.length - 1));
        const p = seq[pv.pos];
        // The page's number, drawn to scale over the image.
        const nums = numbersFor(PM.pagePlan(S.packet, counts()));
        const num = numberHtml(nums, pv.pos, false);
        const found = p.item ? PM.findItem(S.packet, p.item) : null;
        let what;
        if (p.kind === 'file') {
            const item = found.item;
            const ref = PM.itemRefs(item, counts())[p.index];
            what = pageName(item, ref);
            const row = S.table[item.hash];
            page.innerHTML = sheet(ref.rot, imgTag(row, ref.src, 1200, what), 'pk-sheet-large', num);
            const url = thumbUrl(row, ref.src, 1200);
            if (!thumbUrls.has(url)) {
                // Show the small render at once while the large one loads.
                const small = thumbUrl(row, ref.src, 160);
                const img = page.querySelector('img');
                if (thumbUrls.has(small)) showImage(img, small);
                wantThumb(url, true);
            }
        } else if (p.kind === 'contents') {
            // Drawn from the plan's labels; the build plans again, so a
            // file still converting can move them.
            const plan = PM.pagePlan(S.packet, counts());
            const first = seq.findIndex(x => x.kind === 'contents');
            const n = seq.filter(x => x.kind === 'contents').length;
            const part = pv.pos - first;
            what = 'Contents page' + (n > 1 ? ' ' + (part + 1) + ' of ' + n : '');
            page.innerHTML = contentsSheet(plan, part, 'pk-sheet-large', true);
        } else if (p.kind === 'cover' || p.kind === 'divider') {
            const section = p.kind === 'divider' ? PM.findSection(S.packet, p.section).section : null;
            what = p.kind === 'cover' ? 'Cover page' : 'Divider · ' + PM.sectionName(section);
            page.innerHTML = genSheet(p.kind, section, 'pk-sheet-large', num);
        } else {
            what = { blank: 'Blank page', pad: 'Blank page added for double-sided printing' }[p.kind];
            const shape = drawnShape(nums, pv.pos);
            page.innerHTML = sheet(0, '<span class="pk-sheet-note">' + escapeHtml(what) + '</span>', 'pk-sheet-large pk-sheet-blank', num, shape);
            // A row staged before the server sent page sizes has none: the page before's
            // image gives the shape, as it did before.
            const before = !shape && shapeBefore(seq, pv.pos);
            if (before) {
                page.firstElementChild.style.aspectRatio = before;
                page.firstElementChild.style.setProperty('--ar', before);
            }
        }
        title.textContent = 'Page ' + (pv.pos + 1) + ' of ' + seq.length + ' · ' + what;
        sub.textContent = (p.label == null ? 'Not numbered' : (p.print || !S.packet.options.page_numbers ? 'Numbered ' : 'Counts as page ') + p.label)
            + (p.rot ? ' · rotated ' + p.rot + '°' : '') + (p.kind === 'contents' ? ' · numbers are final at build' : '');
        const movable = p.kind === 'file' || p.kind === 'blank';
        $('#pkPvRotL').disabled = p.kind !== 'file';
        $('#pkPvRotR').disabled = p.kind !== 'file';
        $('#pkPvDel').disabled = !movable;
        $('#pkPvMove').disabled = !movable;
        $('#pkPvPrev').disabled = pv.pos === 0;
        $('#pkPvNext').disabled = pv.pos === seq.length - 1;
    }
    // The shape a blank or padding page had before page sizes, from the nearest
    // file page's loaded render; only a row without sizes still needs it
    // (drawnShape gives everything else). Without a render, the packet's
    // paper stands in.
    function shapeBefore(seq, pos) {
        for (let k = pos - 1; k >= 0; k--) {
            const q = seq[k];
            if (q.kind !== 'file') continue;
            const found = PM.findItem(S.packet, q.item);
            const row = found && S.table[found.item.hash];
            if (!row) return null;
            const size = thumbSizes.get(thumbUrl(row, q.src, 1200)) || thumbSizes.get(thumbUrl(row, q.src, 160));
            if (!size) return null;
            const [w, h] = (q.rot || 0) % 180 ? [size[1], size[0]] : size;
            return w + ' / ' + h;
        }
        return null;
    }
    function pvStep(d) {
        const pv = ui.preview;
        if (pv.item) {
            const p = nearestPos(pv.item, d > 0);
            if (p === -1) return;
            pv.item = null;
            pv.pos = p;
        } else {
            const n = previewSeq().length;
            if (pv.pos + d < 0 || pv.pos + d >= n) return;
            pv.pos += d;
        }
        renderPreview();
        say($('#pkPvTitle').textContent);
    }
    function closePreview() {
        if (dialog.open) dialog.close();
    }
    dialog.addEventListener('close', () => {
        const pv = ui.preview;
        ui.preview = null;
        document.body.appendChild(toast);
        const el = previewReturn(pv);
        if (el) el.focus();
    });
    // Where focus goes when the preview closes: the tile or card that opened
    // it; if that page was deleted, the nearest tile of the same item, then
    // its card, then the nearest card that remains.
    function previewReturn(pv) {
        const find = fkey => list.querySelector('[data-fkey="' + fkey + '"]');
        if (!pv) return list.querySelector(openerSel());
        let el = pv.openerKey ? find(pv.openerKey) : null;
        if (el) return el;
        if (pv.openerItem) {
            const tiles = Array.from(list.querySelectorAll('.pk-tile[data-item="' + pv.openerItem + '"] .pk-tile-open'));
            if (tiles.length) return tiles[Math.max(0, Math.min(pv.openerIndex || 0, tiles.length - 1))];
            el = find('c:' + pv.openerItem + ':open');
            if (el) return el;
            const at = pv.order.indexOf(pv.openerItem);
            for (let d = 1; at !== -1 && d < pv.order.length; d++) {
                el = (pv.order[at - d] && find('c:' + pv.order[at - d] + ':open'))
                    || (pv.order[at + d] && find('c:' + pv.order[at + d] + ':open'));
                if (el) return el;
            }
        }
        return list.querySelector(openerSel());
    }
    function currentPage() {
        const pv = ui.preview;
        if (!pv || pv.item) return null;
        const p = previewSeq()[pv.pos];
        return p && (p.kind === 'file' || p.kind === 'blank') ? { item: p.item, index: p.index } : null;
    }
    $('#pkPvClose').addEventListener('click', closePreview);
    $('#pkPvPrev').addEventListener('click', () => pvStep(-1));
    $('#pkPvNext').addEventListener('click', () => pvStep(1));
    $('#pkPvRotL').addEventListener('click', () => { const p = currentPage(); if (p) change(PM.rotatePages(S.packet, S.table, [p], -90), 'Rotated left.'); });
    $('#pkPvRotR').addEventListener('click', () => { const p = currentPage(); if (p) change(PM.rotatePages(S.packet, S.table, [p], 90), 'Rotated right.'); });
    $('#pkPvDel').addEventListener('click', () => {
        const p = currentPage();
        if (!p) return;
        change(PM.deletePages(S.packet, S.table, [p]));
        showToast('Deleted 1 page.', true);
        if (dialog.open) $('#pkPvDel').disabled ? $('#pkPvClose').focus() : $('#pkPvDel').focus();
    });
    $('#pkPvMove').addEventListener('click', () => {
        const p = currentPage();
        if (!p) return;
        const found = PM.findItem(S.packet, p.item);
        const key = found.item.kind === 'blank' ? 'c:' + p.item : keyFor(p);
        closePreview();
        openMoveDialog([key], null);
    });
    dialog.addEventListener('keydown', e => {
        if (e.target !== dialog && e.target.closest('input, select')) return;
        if (e.key === 'ArrowLeft') { e.preventDefault(); pvStep(-1); }
        else if (e.key === 'ArrowRight') { e.preventDefault(); pvStep(1); }
    });
    dialog.addEventListener('click', e => { if (e.target === dialog) closePreview(); });
    // A contents row in the preview goes to its page, as its link does.
    $('#pkPvPage').addEventListener('click', e => {
        const row = e.target.closest('[data-goto]');
        if (!row || !ui.preview) return;
        e.stopPropagation();
        ui.preview.item = null;
        ui.preview.pos = Number(row.dataset.goto);
        renderPreview();
        say($('#pkPvTitle').textContent);
        $('#pkPvClose').focus();
    });
    // Swipe between pages on touch.
    let swipe = null;
    dialog.addEventListener('pointerdown', e => { if (e.pointerType !== 'mouse') swipe = { x: e.clientX, y: e.clientY }; });
    dialog.addEventListener('pointerup', e => {
        if (!swipe) return;
        const dx = e.clientX - swipe.x;
        const dy = e.clientY - swipe.y;
        swipe = null;
        if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) pvStep(dx < 0 ? 1 : -1);
    });

    // ---- Build ----
    const buildMsg = $('#pkBuildMsg');
    $('#pkBuild').addEventListener('click', async () => {
        if (ui.building || !buildReadiness(S, cfg.opsLeft).ok) return;
        ui.building = true;
        ui.result = null;
        $('#pkResult').hidden = true;
        delete buildMsg.dataset.sticky;
        const sent = S.packet;
        buildMsg.textContent = 'Building your packet…';
        buildMsg.className = 'pk-build-msg';
        render();
        let res;
        try {
            res = await postBuild(fetch, S, tabId);
        } catch (e) {
            res = null;
        }
        ui.building = false;
        buildMsg.dataset.sticky = '1';
        if (!res) {
            buildMsg.textContent = 'Network lost. Your arrangement is untouched; try again.';
            buildMsg.className = 'pk-build-msg pk-bad';
            render();
            return;
        }
        if (res.remaining != null && res.remaining !== '') {
            cfg.opsLeft = res.remaining === 'unlimited' ? null : parseInt(res.remaining, 10);
        }
        const c = classify(res.status, res.body);
        if (c.kind === 'ok') {
            const b = res.body;
            const link = $('#pkDownload');
            link.href = '/download?filename=' + encodeURIComponent(b.filename);
            link.setAttribute('download', resultName(S.packet));
            $('#pkResultText').textContent = 'Your packet is ready: ' + plural(b.pages, 'page') + '.';
            ui.result = { packet: sent, filename: b.filename };
            $('#pkResult').hidden = !resultShown(ui.result, S.packet);
            buildMsg.textContent = '';
            render();
            link.focus();
            say('Your packet is ready.');
            return;
        }
        buildMsg.className = 'pk-build-msg pk-bad';
        if (c.kind === 'csrf') { loseSession(); buildMsg.textContent = CSRF_MESSAGE; }
        else if (c.kind === 'bad_items') {
            const items = (res.body && res.body.items) || [];
            items.forEach(it => ui.buildErrors.set(it.id, it.code));
            if (items.length) buildMsg.dataset.sticky = 'items';
            const expired = items.filter(it => it.code === 'expired').map(it => {
                const found = PM.findItem(S.packet, it.id);
                return found && found.item.kind === 'file' && S.table[found.item.hash] ? S.table[found.item.hash].stage_id : null;
            }).filter(Boolean);
            if (expired.length) S = PM.expireStages(S, expired);
            buildMsg.textContent = c.error || 'Some files can’t be used. They are marked below.';
        } else if (c.kind === 'daily_limit') {
            cfg.opsLeft = 0;
            buildMsg.textContent = c.error;
        } else if (c.kind === 'busy') {
            buildMsg.textContent = 'Docist is busy with your other files. Try again in a moment.';
        } else {
            buildMsg.textContent = c.error || 'The build failed. Your arrangement is untouched.';
        }
        say(buildMsg.textContent);
        render();
    });
    $('#pkKeepEditing').addEventListener('click', () => {
        ui.result = null;
        $('#pkResult').hidden = true;
        delete buildMsg.dataset.sticky;
        render();
        $('#pkBuild').focus();
    });

    // ---- SortableJS (optional: the Move menus do everything without it) ----
    let sortables = [];
    function clearSortableSelection() {
        if (!window.Sortable || !Sortable.utils || !Sortable.utils.deselect) return;
        document.querySelectorAll('.pk-msel').forEach(el => {
            try { Sortable.utils.deselect(el); } catch (e) { /* not a sortable child any more */ }
            el.classList.remove('pk-msel');
        });
    }
    // The count badge on the dragged copy. Sortable clones the item into
    // <body> as that copy, so a count set on the item never reaches it: the
    // count is set on the copy, which is already there when onStart runs,
    // or else when it is added.
    let badgeWatch = null;
    function badgeTheCopy(n) {
        if (badgeWatch) { badgeWatch.disconnect(); badgeWatch = null; }
        if (n < 2) return;
        const now = document.querySelector('body > .pk-dragging');
        if (now) { now.dataset.count = n; return; }
        if (typeof MutationObserver === 'undefined') return;
        badgeWatch = new MutationObserver(() => {
            const copy = document.querySelector('body > .pk-dragging');
            if (!copy) return;
            copy.dataset.count = n;
            badgeWatch.disconnect();
            badgeWatch = null;
        });
        badgeWatch.observe(document.body, { childList: true });
    }
    function sortOptions(extra) {
        const opts = {
            animation: reduceMotion ? 0 : 150,
            forceFallback: true,
            fallbackOnBody: true,
            fallbackTolerance: 4,
            delayOnTouchOnly: true,
            delay: 200,
            ghostClass: 'pk-ghost',
            chosenClass: 'pk-chosen',
            fallbackClass: 'pk-dragging',
            filter: 'input, .pk-ibtn, .pk-plus, .pk-cardmsg, .pk-btn',
            preventOnFilter: false,
            multiDrag: true,
            selectedClass: 'pk-msel',
            avoidImplicitDeselect: true,
            onSelect(evt) {
                // Selection lives in the model; Sortable's own click
                // selection is undone at once.
                if (!ui.sel.has(evt.item.dataset.key)) Sortable.utils.deselect(evt.item);
            },
            onChoose(evt) {
                // Carry the model's selection into this container.
                clearSortableSelection();
                const key = evt.item.dataset.key;
                if (ui.sel.has(key)) {
                    Array.from(evt.from.children).forEach(el => {
                        if (ui.sel.has(el.dataset.key)) Sortable.utils.select(el);
                    });
                }
            },
            onStart(evt) {
                closeMenu(false);
                const n = ui.sel.has(evt.item.dataset.key) ? ui.sel.size : 1;
                badgeTheCopy(n);
            },
        };
        return Object.assign(opts, extra);
    }
    // The dragged keys and how many stay before the first of them in the
    // container it was dropped in.
    function dropInfo(evt) {
        const key = evt.item.dataset.key;
        const keys = ui.sel.has(key) ? Array.from(ui.sel) : [key];
        const moving = new Set(keys);
        let index = 0;
        for (const el of Array.from(evt.to.children)) {
            if (moving.has(el.dataset.key)) break;
            if (el.dataset.key) index++;
        }
        return { keys, index };
    }
    // The grid's one Sortable. Every position SortableJS offers goes
    // through gridSlot: onMove refuses one with no slot and keeps the slot
    // of the one it allows, so `pending` is always where the ghost is, and
    // onEnd moves the files there (a drop that changes nothing records
    // nothing). The position is the placeholder's gap among the cells drawn
    // without the moved tiles (gridGap), wherever MultiDrag leaves the
    // other ticked tiles.
    function gridSortable(grid) {
        let pending = null;
        let moving = new Set();
        // A folded tile drags its whole section, to section boundaries only
        // (gridSectionDest); `pending` is then {to}, its new place.
        let section = null;
        const opts = sortOptions({
            group: 'pk-grid',
            draggable: GRID_TARGETS,
            handle: coarse ? '.pk-ggrip' : null,
            filter: 'input, .pk-ibtn, .pk-plus, .pk-gplus, .pk-gtab-btn, .pk-btn, .pk-gdiv, .pk-gempty',
            onMove(evt) {
                const { cells, els } = gridCells(moving);
                // Each child as gridGap reads it: the other ticked tiles
                // MultiDrag leaves drawn are moved tiles, not cells.
                const kids = Array.from(grid.children);
                const drawn = kids.map(el => (!els.includes(el) ? null : el.matches(GRID_TARGETS) ? 'target' : 'cell'));
                const gap = gridGap(drawn, evt.related === grid ? -1 : kids.indexOf(evt.related), evt.willInsertAfter);
                if (section) {
                    const to = gap ? gridSectionDest(cells, gap.q) : null;
                    if (to == null) return false;
                    pending = { to };
                    return true;
                }
                const hit = gap && gridSlot(cells, gap.q, gap.side);
                if (!hit) return false;
                pending = hit;
                const colour = S.packet.sections.length > 1 ? sectionColour(hit.slot.section) : null;
                evt.dragged.style.setProperty('--drop', colour ? colour.colour : 'var(--accent)');
                return true;
            },
            onEnd(evt) {
                const hit = pending;
                const keys = Array.from(moving);
                const sectionId = section;
                pending = null;
                moving = new Set();
                section = null;
                if (sectionId) {
                    if (!hit || !moveSectionTo(sectionId, hit.to, false)) render();
                    return;
                }
                const ids = keys.filter(k => k[0] === 'c').map(k => k.slice(2));
                if (!hit || !ids.length) { render(); return; }
                if (hit.open) openSection(hit.open);
                if (!moveItemsTo(PM.itemOrder(S.packet).map(e => e.item.id).filter(id => ids.includes(id)), hit.slot, false)) render();
            },
        });
        const baseStart = opts.onStart;
        opts.onStart = evt => {
            baseStart(evt);
            pending = null;
            // The dragged copy lives on the body: give it the grid's text size.
            document.body.style.setProperty('--pk-gfont', getComputedStyle(grid).fontSize);
            document.body.style.setProperty('--pk-gtile', ui.tile + 'px');
            const key = evt.item.dataset.key;
            section = key[0] === 'f' ? key.slice(2) : null;
            moving = new Set(ui.sel.has(key) ? Array.from(ui.sel).filter(k => k[0] === 'c') : [key]);
            if (section) {
                const colour = sectionColour(section);
                evt.item.style.setProperty('--drop', colour.colour);
                return;
            }
            // A section whose every drawn file is moving shows its reserve
            // empty tile, so it keeps a cell to drop back into.
            S.packet.sections.forEach(sec => {
                const tiles = Array.from(grid.querySelectorAll(':scope > .pk-gtile[data-section="' + sec.id + '"]'));
                const reserve = grid.querySelector(':scope > .pk-gempty[data-section="' + sec.id + '"]');
                if (tiles.length && reserve && tiles.every(el => moving.has(el.dataset.key))) reserve.style.display = '';
            });
        };
        return new Sortable(grid, opts);
    }
    function bindSortables() {
        sortables.forEach(s => s.destroy());
        sortables = [];
        if (!window.Sortable) return;
        list.querySelectorAll('.pk-items').forEach(el => {
            sortables.push(new Sortable(el, sortOptions({
                group: 'pk-cards',
                draggable: '.pk-card',
                handle: coarse ? '.pk-card-head .pk-handle' : '.pk-card-head',
                onEnd(evt) {
                    const { keys, index } = dropInfo(evt);
                    const ids = keys.filter(k => k[0] === 'c').map(k => k.slice(2));
                    const dest = { section: evt.to.dataset.section, index };
                    if (!moveItemsTo(ids, dest, false)) render();
                },
            })));
        });
        const grid = $('#pkGrid');
        if (grid) sortables.push(gridSortable(grid));
        list.querySelectorAll('.pk-pages').forEach(el => {
            sortables.push(new Sortable(el, sortOptions({
                group: 'pk-pages',
                draggable: '.pk-tile',
                handle: coarse ? '.pk-handle' : null,
                onEnd(evt) {
                    const { keys, index } = dropInfo(evt);
                    const targets = keys.filter(k => k[0] === 'p').map(k => ({ item: k.split(':')[1], index: Number(k.split(':')[2]) }));
                    const dest = { item: evt.to.dataset.item, index };
                    if (!movePagesTo(targets, dest, false, 'open')) render();
                },
            })));
        });
    }

    // ---- Start ----
    // SortableJS loads async, so it never holds this script.
    // If it arrives after the first render, bind then.
    const sortableTag = $('#pkSortable');
    if (!window.Sortable && sortableTag) sortableTag.addEventListener('load', () => bindSortables());
    fetch('/formats').then(r => r.json()).then(data => {
        accepted = (data.extensions || []).map(e => e.toLowerCase());
        fileInput.setAttribute('accept', accepted.join(','));
        $('#pkFormats').textContent = 'Accepts ' + accepted.map(e => e.replace(/^\./, '').toUpperCase()).join(', ') + '.';
    }).catch(() => { $('#pkFormats').textContent = ''; });

    if (store) PM.pruneDrafts(store, Date.now(), cfg.maxHours * 3600 * 1000, PM.DRAFTS_KEPT);
    const own = store ? PM.loadDraft(store, tabId) : null;
    render();
    if (hasItems(own)) {
        restoreFrom(own);
    } else if (store) {
        const latest = PM.latestDraft(store, tabId);
        if (latest && hasItems(latest.draft)) {
            const n = PM.itemOrder(latest.draft.packet).length;
            $('#pkRestoreText').textContent = 'Restore your last packet? (' + plural(n, 'item') + ', saved '
                + new Date(latest.saved).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) + ')';
            $('#pkRestore').hidden = false;
            $('#pkRestoreYes').addEventListener('click', () => {
                $('#pkRestore').hidden = true;
                restoreFrom(latest.draft);
                say('Packet restored.');
            });
            $('#pkRestoreNo').addEventListener('click', () => { $('#pkRestore').hidden = true; });
        }
    }
}

if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initPacket);
    else initPacket();
}

// ======================= CommonJS export guard ============================
if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        escapeHtml,
        formatMb,
        retryAfterMs,
        classify,
        quotaMessage,
        stageFile,
        postHold,
        buildStages,
        buildReadiness,
        clearBuildErrors,
        resultShown,
        postBuild,
        stageWithRelief,
        createStageQueue,
        statusText,
        resultName,
        plusEntries,
        dropTarget,
        DEFAULT_VIEW,
        storedView,
        tileSize,
        gridThumbWidth,
        gridTracks,
        SECTION_COLOURS,
        sectionColour,
        gridSlot,
        gridGap,
        gridDropTarget,
        gridRowDest,
        gridSectionDest,
        sectionDeleteFocus,
        createPending,
        itemCodeText,
        numberBox,
        numberLayer,
        isPlaceholderPng,
        CSRF_MESSAGE,
    };
}
