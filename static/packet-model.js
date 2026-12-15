// ---------------------------------------------------------------------------
// Docist packet builder: the client model
//
// Pure functions only. The page script (static/packet.js) holds one state
// object and changes it only through these, then re-renders:
//
//   state = { packet, past, future, table }
//
// - packet: the JSON document sent to /packet/build. File items name
//   their file by the SHA-256 of its bytes, never by stage id.
// - past / future: snapshot undo stacks of earlier packets, capped at 100.
// - table: the binding table, one row per hash: the bound stage (stage_id,
//   key, page count, bytes, and its pages' sizes when the server gave them), the file's
//   name and type, and a status. Rows
//   change outside the undo history and never change the packet, except
//   that binding a new stage resets page edits that no longer fit.
//
// Every function takes its inputs and returns new values; nothing here
// mutates an argument or touches the DOM, storage or the network. Storage
// helpers take the storage object as an argument and swallow its errors,
// as static/paper.js does. A CommonJS export guard at the bottom exposes
// everything to node:test.
// ---------------------------------------------------------------------------

const UNDO_CAP = 100;
const PAPERS = ['letter', 'a4'];
const NUMBER_POSITIONS = ['bottom-right', 'bottom-center', 'bottom-left'];
const ROTATIONS = [0, 90, 180, 270];
const DRAFT_PREFIX = 'packet-draft:';
const DRAFTS_KEPT = 10;
const DRAFT_MAX_AGE_MS = 24 * 60 * 60 * 1000;   // DOCIST_STAGING_MAX_HOURS
// The cover's text fields and the longest text the page lets each
// one hold. The server takes any length and cuts what doesn't fit its page.
const COVER_FIELDS = ['title', 'subtitle', 'date', 'note'];
const TEXT_MAX = { title: 120, subtitle: 160, date: 60, note: 200, section: 120, label: 200 };
const UNTITLED_SECTION = 'Untitled section';

// Row statuses kept in the table. 'stale' is never stored: a ready non-PDF
// row whose key has another paper reads as stale (rowStatus), so undoing a
// paper change makes rows stale again without touching the table.
const STATUSES = ['waiting', 'uploading', 'ready', 'failed', 'expired'];

// ============================ Small helpers ===============================

function clone(value) {
    return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function sectionsOf(packet) {
    return packet.sections || [];
}

// [{section, item, s, i}] in packet order.
function itemOrder(packet) {
    const out = [];
    sectionsOf(packet).forEach((section, s) => {
        section.items.forEach((item, i) => out.push({ section, item, s, i }));
    });
    return out;
}

function findItem(packet, itemId) {
    for (const entry of itemOrder(packet)) {
        if (entry.item.id === itemId) return entry;
    }
    return null;
}

function findSection(packet, sectionId) {
    const s = sectionsOf(packet).findIndex(sec => sec.id === sectionId);
    return s === -1 ? null : { section: packet.sections[s], s };
}

// The next free id with this prefix ('i' for items, 's' for sections):
// one past the highest number in use in the packet.
function idMaker(packet, prefix) {
    let max = 0;
    const scan = id => {
        const m = typeof id === 'string' && id.startsWith(prefix) ? /^\D+(\d+)$/.exec(id) : null;
        if (m) max = Math.max(max, Number(m[1]));
    };
    sectionsOf(packet).forEach(sec => {
        scan(sec.id);
        sec.items.forEach(item => scan(item.id));
    });
    return () => prefix + (++max);
}

// Ids of items in `after` that weren't in `before` (for focusing new cards).
function newItemIds(before, after) {
    const old = new Set(itemOrder(before).map(e => e.item.id));
    return itemOrder(after).map(e => e.item.id).filter(id => !old.has(id));
}

// Lowercase extension without the dot, or ''.
function fileType(name) {
    const i = String(name).lastIndexOf('.');
    return i === -1 ? '' : String(name).slice(i + 1).toLowerCase();
}

// ============================ The packet ==================================

function defaultOptions(paper) {
    return {
        paper: PAPERS.includes(paper) ? paper : 'letter',
        page_numbers: true,
        number_position: 'bottom-right',
        start_number: 1,
        number_generated: false,
        bookmarks: true,
        contents: false,
        recto_starts: false,
    };
}

// A new packet: one untitled section, not shown as a heading.
function emptyPacket(paper) {
    return {
        version: 1,
        title: '',
        options: defaultOptions(paper),
        cover: null,
        sections: [{ id: 's1', title: '', divider: false, items: [] }],
    };
}

function emptyState(paper) {
    return { packet: emptyPacket(paper), past: [], future: [], table: {} };
}

// Where a slot is: {section: id, index} is the gap before the index-th item
// of that section, counted without the items being moved. null means the end
// of the last section.
function resolveSlot(packet, at) {
    const sections = sectionsOf(packet);
    if (!at || at.section == null) {
        const last = sections[sections.length - 1];
        return { s: sections.length - 1, index: last.items.length };
    }
    const found = findSection(packet, at.section);
    if (!found) return resolveSlot(packet, null);
    const n = found.section.items.length;
    const index = at.index == null ? n : Math.max(0, Math.min(n, at.index));
    return { s: found.s, index };
}

// Add file items at a slot. `files` is [{hash, label}]. Each becomes a file
// item with all pages of its stage (pages: null), in the packet from the drop.
function addFiles(packet, files, at) {
    if (!files || !files.length) return packet;
    const next = clone(packet);
    const id = idMaker(next, 'i');
    const slot = resolveSlot(next, at);
    const items = files.map(f => ({
        id: id(), kind: 'file', hash: f.hash, label: String(f.label || 'file'), pages: null,
    }));
    next.sections[slot.s].items.splice(slot.index, 0, ...items);
    return next;
}

// One line of text, trimmed and capped: the fields are short single lines.
function cleanText(value, max) {
    const text = String(value == null ? '' : value).replace(/[\u0000-\u001f\u007f\s]+/g, ' ').trim();
    return max ? text.slice(0, max).trim() : text;
}

// ---- Text on generated pages: what the PDF prints ----
// pdf_ops/packet.py draws cover and divider text in ReportLab's Helvetica,
// which falls back to Symbol (Greek, maths) and ZapfDingbats and draws a
// box (ZapfDingbats "n", ■) for any other character. These are the code
// points that print, after the server's cleaning. The table is pinned to
// ReportLab by tests/backend/test_packet_pipeline.py.
const PDF_TEXT_RANGES = [
    [0x20, 0x7E], [0xA1, 0xAC], [0xAE, 0xFF], [0x152, 0x153], [0x160, 0x161], [0x178, 0x178],
    [0x17D, 0x17E], [0x192, 0x192], [0x2C6, 0x2C6], [0x2DC, 0x2DC], [0x391, 0x3A1],
    [0x3A3, 0x3A9], [0x3B1, 0x3C9], [0x3D1, 0x3D2], [0x3D5, 0x3D6], [0x2013, 0x2014],
    [0x2018, 0x201A], [0x201C, 0x201E], [0x2020, 0x2022], [0x2026, 0x2026], [0x2030, 0x2030],
    [0x2032, 0x2033], [0x2039, 0x203A], [0x2044, 0x2044], [0x20AC, 0x20AC], [0x2111, 0x2111],
    [0x2118, 0x2118], [0x211C, 0x211C], [0x2122, 0x2122], [0x2126, 0x2126], [0x2135, 0x2135],
    [0x2190, 0x2195], [0x21B5, 0x21B5], [0x21D0, 0x21D4], [0x2200, 0x2200], [0x2202, 0x2203],
    [0x2205, 0x2209], [0x220B, 0x220B], [0x220F, 0x220F], [0x2211, 0x2212], [0x2217, 0x2217],
    [0x221A, 0x221A], [0x221D, 0x221E], [0x2220, 0x2220], [0x2227, 0x222B], [0x2234, 0x2234],
    [0x223C, 0x223C], [0x2245, 0x2245], [0x2248, 0x2248], [0x2260, 0x2261], [0x2264, 0x2265],
    [0x2282, 0x2284], [0x2286, 0x2287], [0x2295, 0x2295], [0x2297, 0x2297], [0x22A5, 0x22A5],
    [0x22C5, 0x22C5], [0x2320, 0x2321], [0x2329, 0x232A], [0x2460, 0x2469], [0x25A0, 0x25A0],
    [0x25B2, 0x25B2], [0x25BC, 0x25BC], [0x25C6, 0x25C6], [0x25CA, 0x25CA], [0x25CF, 0x25CF],
    [0x25D7, 0x25D7], [0x2605, 0x2605], [0x260E, 0x260E], [0x261B, 0x261B], [0x261E, 0x261E],
    [0x2660, 0x2660], [0x2663, 0x2663], [0x2665, 0x2666], [0x2701, 0x2704], [0x2706, 0x2709],
    [0x270C, 0x2727], [0x2729, 0x274B], [0x274D, 0x274D], [0x274F, 0x2752], [0x2756, 0x2756],
    [0x2758, 0x275E], [0x2761, 0x2794], [0x2798, 0x27AF], [0x27B1, 0x27BE]
];
const PDF_BOX = '\u25a0';

function pdfPrints(cp) {
    let lo = 0;
    let hi = PDF_TEXT_RANGES.length - 1;
    while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        const [a, b] = PDF_TEXT_RANGES[mid];
        if (cp < a) hi = mid - 1;
        else if (cp > b) lo = mid + 1;
        else return true;
    }
    return false;
}

// The server's _clean: every character Python counts as not printable
// (categories C and Z, but the plain space) is a space; runs of spaces are
// one; the ends are trimmed.
function pdfClean(value) {
    return String(value == null ? '' : value).replace(/[\p{C}\p{Z}]/gu, ' ').replace(/ +/g, ' ').trim();
}

// `value` as the generated page prints it: cleaned, and each character the
// fonts can't draw a box. The preview draws this, so it matches the PDF.
function pdfText(value) {
    let out = '';
    for (const ch of pdfClean(value)) out += pdfPrints(ch.codePointAt(0)) ? ch : PDF_BOX;
    return out;
}

// The distinct characters in `values` that would print as a box, in order.
function unprintable(values) {
    const seen = [];
    (values || []).forEach(v => {
        for (const ch of pdfClean(v)) {
            if (!pdfPrints(ch.codePointAt(0)) && !seen.includes(ch)) seen.push(ch);
        }
    });
    return seen;
}

// Insert a generated page or flag. 'blank' is an item at the slot. 'divider'
// turns the slot's section divider on. 'cover' sets the packet's one cover
// (the plan always puts it first).
function insertGenerated(packet, kind, at, fields) {
    const next = clone(packet);
    if (kind === 'blank') {
        const slot = resolveSlot(next, at);
        next.sections[slot.s].items.splice(slot.index, 0, { id: idMaker(next, 'i')(), kind: 'blank' });
        return next;
    }
    if (kind === 'divider') {
        const slot = resolveSlot(next, at);
        if (next.sections[slot.s].divider) return packet;
        next.sections[slot.s].divider = true;
        return next;
    }
    if (kind === 'cover') return setCover(packet, fields || {});
    return packet;
}

// ---- Cover and dividers (flags, not items) ----

// Set the packet's one cover from {title, subtitle, date, note}. The same
// text as now is no change.
function setCover(packet, fields) {
    const f = fields || {};
    const cover = {};
    COVER_FIELDS.forEach(k => { cover[k] = cleanText(f[k], TEXT_MAX[k]); });
    if (packet.cover && COVER_FIELDS.every(k => packet.cover[k] === cover[k])) return packet;
    const next = clone(packet);
    next.cover = cover;
    return next;
}

function removeCover(packet) {
    if (!packet.cover) return packet;
    const next = clone(packet);
    next.cover = null;
    return next;
}

function setDivider(packet, sectionId, on) {
    const found = findSection(packet, sectionId);
    if (!found || !!found.section.divider === !!on) return packet;
    const next = clone(packet);
    next.sections[found.s].divider = !!on;
    return next;
}

// "Add dividers to all sections" is one action.
function addDividers(packet) {
    if (sectionsOf(packet).every(sec => sec.divider)) return packet;
    const next = clone(packet);
    next.sections.forEach(sec => { sec.divider = true; });
    return next;
}

// What a section is called on the page, its divider and in the outline.
function sectionName(section) {
    return (section && section.title) || UNTITLED_SECTION;
}

function removeItems(packet, itemIds) {
    const drop = new Set(itemIds);
    if (!itemOrder(packet).some(e => drop.has(e.item.id))) return packet;
    const next = clone(packet);
    next.sections.forEach(sec => { sec.items = sec.items.filter(item => !drop.has(item.id)); });
    return next;
}

// Every item gone, sections reset to one; options and cover kept.
function clearPacket(packet) {
    if (!itemOrder(packet).length && sectionsOf(packet).length === 1) return packet;
    const next = clone(packet);
    next.sections = [{ id: next.sections[0].id, title: '', divider: false, items: [] }];
    return next;
}

// Copies of whole items, each right after its original.
function duplicateItems(packet, itemIds) {
    const want = new Set(itemIds);
    if (!want.size) return packet;
    const next = clone(packet);
    const id = idMaker(next, 'i');
    let changed = false;
    next.sections.forEach(sec => {
        const out = [];
        sec.items.forEach(item => {
            out.push(item);
            if (want.has(item.id)) {
                out.push(Object.assign(clone(item), { id: id() }));
                changed = true;
            }
        });
        sec.items = out;
    });
    return changed ? next : packet;
}

// A file item's label: its line in the contents and its bookmark.
// One line, capped like the other text the page sends; empty keeps the old.
function setLabel(packet, itemId, label) {
    const found = findItem(packet, itemId);
    const text = cleanText(label, TEXT_MAX.label);
    if (!found || found.item.kind !== 'file' || !text || found.item.label === text) return packet;
    const next = clone(packet);
    findItem(next, itemId).item.label = text;
    return next;
}

// Move whole items to a slot, keeping their relative packet order. The slot
// index counts the target section's items without the moved ones.
function moveItems(packet, itemIds, at) {
    const want = new Set(itemIds);
    const moved = itemOrder(packet).filter(e => want.has(e.item.id)).map(e => e.item);
    if (!moved.length) return packet;
    const next = clone(packet);
    next.sections.forEach(sec => { sec.items = sec.items.filter(item => !want.has(item.id)); });
    const slot = resolveSlot(next, at);
    next.sections[slot.s].items.splice(slot.index, 0, ...clone(moved));
    return JSON.stringify(next) === JSON.stringify(packet) ? packet : next;
}

function moveItem(packet, itemId, at) {
    return moveItems(packet, [itemId], at);
}

// ---- Sections (the page's section UI is in packet.js) ----

function addSection(packet, title, index) {
    const next = clone(packet);
    const section = { id: idMaker(next, 's')(), title: cleanText(title, TEXT_MAX.section) || 'New section', divider: false, items: [] };
    const at = index == null ? next.sections.length : Math.max(0, Math.min(next.sections.length, index));
    next.sections.splice(at, 0, section);
    return next;
}

function renameSection(packet, sectionId, title) {
    const found = findSection(packet, sectionId);
    const text = cleanText(title, TEXT_MAX.section);
    if (!found || found.section.title === text) return packet;
    const next = clone(packet);
    next.sections[found.s].title = text;
    return next;
}

// Delete a section; its items move to the end of the previous section (or
// the start of the next one when it is the first).
function deleteSection(packet, sectionId) {
    const found = findSection(packet, sectionId);
    if (!found || packet.sections.length < 2) return packet;
    const next = clone(packet);
    const [gone] = next.sections.splice(found.s, 1);
    if (found.s > 0) next.sections[found.s - 1].items.push(...gone.items);
    else next.sections[0].items.unshift(...gone.items);
    return next;
}

function moveSection(packet, sectionId, index) {
    const found = findSection(packet, sectionId);
    if (!found) return packet;
    const to = Math.max(0, Math.min(packet.sections.length - 1, index));
    if (to === found.s) return packet;
    const next = clone(packet);
    const [sec] = next.sections.splice(found.s, 1);
    next.sections.splice(to, 0, sec);
    return next;
}

// ---- Options ----

function setOption(packet, name, value) {
    if (!(name in packet.options) || name === 'paper') return packet;
    let v = value;
    if (name === 'number_position' && !NUMBER_POSITIONS.includes(v)) return packet;
    if (name === 'start_number') {
        v = parseInt(v, 10);
        if (!Number.isFinite(v) || v < 1) v = 1;
    } else if (name !== 'number_position') {
        v = !!v;
    }
    if (packet.options[name] === v) return packet;
    const next = clone(packet);
    next.options[name] = v;
    return next;
}

function toggleOption(packet, name) {
    return setOption(packet, name, !packet.options[name]);
}

// Change the paper: one undo step on options alone. Rows that no
// longer match read as stale (rowStatus) and packet.js stages them again.
function setPaper(packet, paper) {
    if (!PAPERS.includes(paper) || packet.options.paper === paper) return packet;
    const next = clone(packet);
    next.options.paper = paper;
    return next;
}

// ============================ Pages =======================================

// The refs an item gives now: its explicit refs, or all pages of a ready
// stage for pages: null, or none. `counts` maps hash to the page count of a
// ready row (readyCounts).
function itemRefs(item, counts) {
    if (item.kind !== 'file') return [];
    const n = counts[item.hash];
    if (n == null) return [];
    if (item.pages) return item.pages;
    return Array.from({ length: n }, (_, i) => ({ src: i, rot: 0 }));
}

// Page-level edits need explicit refs: write them with the bound stage's key
// and page count. `rows` is the table.
function materialize(item, rows) {
    if (item.kind !== 'file' || item.pages) return item;
    const row = rows[item.hash];
    if (!row || !row.stage_id || row.pages == null) return item;
    return Object.assign({}, item, {
        key: row.key, src_pages: row.pages,
        pages: Array.from({ length: row.pages }, (_, i) => ({ src: i, rot: 0 })),
    });
}

// Normalise page targets [{item, index}] to a map itemId -> Set(index),
// dropping targets that don't exist.
function targetMap(packet, table, targets) {
    const counts = readyCounts(table, packet);
    const map = new Map();
    (targets || []).forEach(t => {
        const found = findItem(packet, t.item);
        if (!found) return;
        const n = found.item.kind === 'blank' ? 1 : itemRefs(found.item, counts).length;
        if (!(t.index >= 0 && t.index < n)) return;
        if (!map.has(t.item)) map.set(t.item, new Set());
        map.get(t.item).add(t.index);
    });
    return map;
}

// Apply `fn(refs, indexes) -> refs` to every targeted file item, after
// materialising it. Items left with no refs are removed. Targets on a blank
// item act on the whole item when `blankFn` returns a list in its place.
function editPages(packet, table, targets, fn, blankFn) {
    const map = targetMap(packet, table, targets);
    if (!map.size) return packet;
    const next = clone(packet);
    const id = idMaker(next, 'i');
    next.sections.forEach(sec => {
        const out = [];
        sec.items.forEach(item => {
            const idx = map.get(item.id);
            if (!idx) { out.push(item); return; }
            if (item.kind === 'blank') {
                out.push(...(blankFn ? blankFn(item, id) : [item]));
                return;
            }
            const m = materialize(item, table);
            const pages = fn(m.pages.slice(), idx);
            if (pages.length) out.push(Object.assign({}, m, { pages }));
        });
        sec.items = out;
    });
    return next;
}

function rotatePages(packet, table, targets, delta) {
    const d = ((Number(delta) % 360) + 360) % 360;
    if (!ROTATIONS.includes(d) || d === 0) return packet;
    return editPages(packet, table, targets,
        (refs, idx) => refs.map((r, i) => idx.has(i) ? { src: r.src, rot: (r.rot + d) % 360 } : r));
}

function deletePages(packet, table, targets) {
    return editPages(packet, table, targets,
        (refs, idx) => refs.filter((_, i) => !idx.has(i)),
        () => []);
}

// Each targeted page is copied right after itself.
function duplicatePages(packet, table, targets) {
    return editPages(packet, table, targets,
        (refs, idx) => refs.flatMap((r, i) => idx.has(i) ? [r, { src: r.src, rot: r.rot }] : [r]),
        (item, id) => [item, { id: id(), kind: 'blank' }]);
}

// Rotate every page of whole items (bulk rotate on selected cards).
function rotateItems(packet, table, itemIds, delta) {
    const counts = readyCounts(table, packet);
    const targets = [];
    itemOrder(packet).forEach(({ item }) => {
        if (!itemIds.includes(item.id) || item.kind !== 'file') return;
        itemRefs(item, counts).forEach((_, index) => targets.push({ item: item.id, index }));
    });
    return rotatePages(packet, table, targets, delta);
}

// Rejoin adjacent explicit runs of one file with the same label, key and
// page count, but only where the move itself put them side by side. Each
// item has an origin: the destination's split parts, and runs of its own
// pages placed back into it, have the destination's id; other placed runs
// have their own new id; everything else its own id. Two runs join when
// they share an origin, or when their origins were not neighbours in the
// packet before the move. Runs that were already neighbours, such as a
// duplicated card and its original, stay apart.
// The joined item keeps an id from before the move (`known`) when one of
// the two had it, so focus and expanded state follow it.
function mergeRuns(items, known, originOf, wasNext) {
    const out = [];
    let end = null;     // origin of the last run joined into out's last item
    items.forEach(item => {
        const prev = out[out.length - 1];
        const origin = originOf(item);
        if (prev && prev.kind === 'file' && item.kind === 'file' && prev.pages && item.pages
            && prev.hash === item.hash && prev.label === item.label
            && prev.key === item.key && prev.src_pages === item.src_pages
            && (end === origin || !wasNext.has(end + '|' + origin))) {
            const id = known && !known.has(prev.id) && known.has(item.id) ? item.id : prev.id;
            out[out.length - 1] = Object.assign({}, prev, { id, pages: prev.pages.concat(item.pages) });
        } else {
            out.push(item);
        }
        end = origin;
    });
    return out;
}

// Move pages, keeping their packet order. `dest` is one of:
//   {item, index}     into that item's run, before its index-th page counted
//                     without the moved pages. A page of another file splits
//                     the run into two items with the moved run between.
//   {section, index}  a gap between items: the moved pages become runs of
//                     their own there (index counts items as resolveSlot).
// Items emptied by the move are removed; the destination survives even if
// every one of its own pages moved.
function movePages(packet, table, targets, dest) {
    const map = targetMap(packet, table, targets);
    if (!map.size || !dest) return packet;
    const next = clone(packet);
    const id = idMaker(next, 'i');
    const MARK = { mark: true };

    // 1. Lift the moved pages out, in packet order, each with its source
    //    item's hash, label, key and page count.
    const moved = [];
    next.sections.forEach(sec => {
        sec.items = sec.items.map(item => {
            const idx = map.get(item.id);
            if (!idx) return item;
            if (item.kind === 'blank') {
                moved.push({ blank: true });
                return Object.assign({}, item, { gone: true });
            }
            const m = materialize(item, table);
            const keep = [];
            m.pages.forEach((ref, i) => {
                if (idx.has(i)) moved.push({ from: item.id, hash: m.hash, label: m.label, key: m.key, src_pages: m.src_pages, ref });
                else keep.push(ref);
            });
            return Object.assign({}, m, { pages: keep });
        });
    });

    // 2. Runs of consecutive moved pages from one file become one item.
    const runs = [];
    const fromDest = new Set();         // runs holding pages of the destination item
    const origin = new Map();           // item -> origin id, for mergeRuns
    moved.forEach(p => {
        const last = runs[runs.length - 1];
        if (p.blank) { runs.push({ id: id(), kind: 'blank' }); return; }
        if (last && last.kind === 'file' && last.hash === p.hash && last.label === p.label
            && last.key === p.key && last.src_pages === p.src_pages) {
            last.pages.push(p.ref);
            if (p.from === dest.item) fromDest.add(last);
            return;
        }
        const run = { id: id(), kind: 'file', hash: p.hash, label: p.label, key: p.key, src_pages: p.src_pages, pages: [p.ref] };
        if (p.from === dest.item) fromDest.add(run);
        runs.push(run);
    });

    // 3. Place them.
    let placed = false;
    if (dest.item != null) {
        next.sections.forEach(sec => {
            const out = [];
            sec.items.forEach(item => {
                if (item.id !== dest.item || placed) { out.push(item); return; }
                placed = true;
                if (item.kind === 'blank' || item.gone || !materialize(item, table).pages) {
                    // A blank (or a card with no pages yet) takes the moved
                    // pages before it at index 0, else after it.
                    out.push(...(dest.index ? [item, ...runs] : [...runs, item]));
                    return;
                }
                const m = materialize(item, table);
                const refs = m.pages;
                const k = Math.max(0, Math.min(refs.length, dest.index == null ? refs.length : dest.index));
                // The part with pages keeps the item's id where it can.
                const before = Object.assign({}, m, { id: k > 0 ? m.id : id(), pages: refs.slice(0, k) });
                const after = Object.assign({}, m, { id: k > 0 ? id() : m.id, pages: refs.slice(k) });
                origin.set(before, m.id);
                origin.set(after, m.id);
                runs.forEach(run => { if (fromDest.has(run)) origin.set(run, m.id); });
                out.push(before, ...runs, after);
            });
            sec.items = out;
        });
    }
    if (!placed) {
        // A gap between items. Resolve it before emptied items are dropped,
        // counting only the items that keep pages, as the caller saw them.
        const slot = resolveSlot(next, dest.item != null ? null : dest);
        const sec = next.sections[slot.s];
        let seen = 0;
        let at = sec.items.length;
        for (let i = 0; i < sec.items.length; i++) {
            const item = sec.items[i];
            const empty = item.gone || (item.kind === 'file' && item.pages && !item.pages.length);
            if (empty) continue;
            if (seen === slot.index) { at = i; break; }
            seen++;
        }
        sec.items.splice(at, 0, MARK);
        sec.items = sec.items.flatMap(item => item === MARK ? runs : [item]);
    }

    // 4. Drop emptied items and rejoin runs the move put side by side.
    const known = new Set(itemOrder(packet).map(e => e.item.id));
    const wasNext = new Set();
    packet.sections.forEach(sec => sec.items.forEach((item, i) => {
        if (i) wasNext.add(sec.items[i - 1].id + '|' + item.id);
    }));
    const originOf = item => origin.get(item) || item.id;
    next.sections.forEach(sec => {
        sec.items = mergeRuns(sec.items.filter(item =>
            !item.gone && !(item.kind === 'file' && item.pages && !item.pages.length)), known, originOf, wasNext);
    });
    return JSON.stringify(next) === JSON.stringify(packet) ? packet : next;
}

// ---- Page order and step targets for the Move menus ----

// Every page the packet's items give, in order: [{item, index, section}].
// Blank items give one page. Generated flags (cover, dividers, padding) are
// not movable, so they are not here; pagePlan has them.
function pageOrder(packet, counts) {
    const out = [];
    sectionsOf(packet).forEach(sec => {
        sec.items.forEach(item => {
            const n = item.kind === 'blank' ? 1 : itemRefs(item, counts).length;
            for (let index = 0; index < n; index++) out.push({ item: item.id, index, section: sec.id });
        });
    });
    return out;
}

// Destination for an item's Move menu step: 'start', 'earlier', 'later',
// 'end'. Steps cross section boundaries. null when it can't move that way.
function itemStepDest(packet, itemId, where) {
    const found = findItem(packet, itemId);
    if (!found) return null;
    const sections = packet.sections;
    const { s, i } = found;
    const n = sections[s].items.length;
    if (where === 'start') {
        return s === 0 && i === 0 ? null : { section: sections[0].id, index: 0 };
    }
    if (where === 'end') {
        const last = sections.length - 1;
        return s === last && i === n - 1 ? null : { section: sections[last].id, index: null };
    }
    if (where === 'earlier') {
        if (i > 0) return { section: sections[s].id, index: i - 1 };
        return s > 0 ? { section: sections[s - 1].id, index: null } : null;
    }
    if (where === 'later') {
        if (i < n - 1) return { section: sections[s].id, index: i + 1 };
        return s < sections.length - 1 ? { section: sections[s + 1].id, index: 0 } : null;
    }
    return null;
}

// Destination for a page's Move menu step. Earlier and Later swap it with
// the page before or after it in the packet, even across files; Start and
// End go to the start or end of its own run.
function pageStepDest(packet, table, page, where) {
    const counts = readyCounts(table, packet);
    const order = pageOrder(packet, counts);
    const k = order.findIndex(p => p.item === page.item && p.index === page.index);
    if (k === -1) return null;
    const found = findItem(packet, page.item);
    if (found.item.kind === 'blank') {
        // A blank page is a whole item: move it as one.
        return null;
    }
    const n = itemRefs(found.item, counts).length;
    if (where === 'start') return page.index === 0 ? null : { item: page.item, index: 0 };
    if (where === 'end') return page.index === n - 1 ? null : { item: page.item, index: n - 1 };
    const other = order[where === 'earlier' ? k - 1 : k + 1];
    if (!other) return null;
    const target = findItem(packet, other.item).item;
    if (target.kind === 'blank') {
        // Hop over a blank: land in the gap on its far side. Gap indexes
        // count the items that keep pages, so a one-page source item before
        // the blank in its section no longer counts.
        const at = findItem(packet, other.item);
        if (where === 'earlier') return { section: at.section.id, index: at.i };
        const src = findItem(packet, page.item);
        const emptied = n === 1 && src.s === at.s && src.i < at.i;
        return { section: at.section.id, index: at.i + 1 - (emptied ? 1 : 0) };
    }
    // Index counted without the moved page: before `other` for earlier,
    // after it for later.
    let index = where === 'earlier' ? other.index : other.index + 1;
    if (other.item === page.item && page.index < index) index -= 1;
    return { item: other.item, index };
}

// Destination for "Move to position…" next to an item: before or after it,
// as a slot counted without the moved items. null when the target is moved.
function itemDestNear(packet, movedIds, targetId, after) {
    const moved = new Set(movedIds);
    const found = findItem(packet, targetId);
    if (!found || moved.has(targetId)) return null;
    const index = found.section.items.slice(0, found.i).filter(item => !moved.has(item.id)).length;
    return { section: found.section.id, index: index + (after ? 1 : 0) };
}

// Destination for "Move to position…" next to a page: before or after it in
// its run, counted without the moved pages. A blank target is one page.
function pageDestNear(packet, table, targets, target, after) {
    const map = targetMap(packet, table, targets);
    const own = map.get(target.item);
    if (own && own.has(target.index)) return null;
    const found = findItem(packet, target.item);
    if (!found) return null;
    if (found.item.kind === 'blank') return { item: target.item, index: after ? 1 : 0 };
    let index = target.index;
    if (own) own.forEach(i => { if (i < target.index) index--; });
    return { item: target.item, index: index + (after ? 1 : 0) };
}

// Where the first moved page lands in pageOrder after movePages, so the page
// script can keep focus on it. Counts the pages that stay, before the dest.
function movedFirstIndex(packet, table, targets, dest) {
    const counts = readyCounts(table, packet);
    const map = targetMap(packet, table, targets);
    const stays = p => !(map.get(p.item) && map.get(p.item).has(p.index));
    const order = pageOrder(packet, counts);
    if (dest.item != null) {
        const found = findItem(packet, dest.item);
        if (found) {
            const items = itemOrder(packet);
            const stop = items.findIndex(e => e.item.id === dest.item);
            const ahead = new Set(items.slice(0, stop).map(e => e.item.id));
            const before = order.filter(p => ahead.has(p.item) && stays(p)).length;
            if (found.item.kind === 'blank') return before + (dest.index ? 1 : 0);
            const own = order.filter(p => p.item === dest.item && stays(p)).length;
            return before + Math.max(0, Math.min(own, dest.index == null ? own : dest.index));
        }
    }
    const slot = resolveSlot(packet, dest.item != null ? null : dest);
    const sec = packet.sections[slot.s];
    // Items the move doesn't empty, as movePages counts the slot.
    const keeps = item => {
        const own = order.filter(p => p.item === item.id);
        return !own.length || own.some(stays);
    };
    const anchor = sec.items.filter(keeps)[slot.index];
    const items = itemOrder(packet);
    const stop = anchor ? items.findIndex(e => e.item.id === anchor.id)
        : items.filter(e => e.s <= slot.s).length;
    const ahead = new Set(items.slice(0, stop).map(e => e.item.id));
    return order.filter(p => ahead.has(p.item) && stays(p)).length;
}

// ============================ Binding table ===============================

function keyParts(key) {
    const [hash = '', engine = '', paper = ''] = String(key || '').split(':');
    return { hash, engine, paper };
}

function isPdfKey(key) {
    const p = keyParts(key);
    return p.engine === '' && p.paper === '';
}

// A row's status as shown: the stored one, except that a bound non-PDF row
// converted on another paper than the packet's reads 'stale'.
function rowStatus(row, packet) {
    if (!row) return 'expired';
    if (row.status === 'ready' && row.key && !isPdfKey(row.key)
        && keyParts(row.key).paper !== packet.options.paper) return 'stale';
    return row.status;
}

// hash -> page count for every row that is ready now.
function readyCounts(table, packet) {
    const counts = {};
    Object.keys(table || {}).forEach(hash => {
        const row = table[hash];
        if (rowStatus(row, packet) === 'ready' && row.pages != null) counts[hash] = row.pages;
    });
    return counts;
}

// Set fields on one row (creating it), leaving the packet alone.
function setRow(table, hash, patch) {
    return Object.assign({}, table, { [hash]: Object.assign({}, table[hash] || {}, patch) });
}

// Hashes the packet's file items name.
function packetHashes(packet) {
    const out = new Set();
    itemOrder(packet).forEach(({ item }) => { if (item.kind === 'file') out.add(item.hash); });
    return out;
}

function namedHashes(state) {
    const out = packetHashes(state.packet);
    state.past.concat(state.future).forEach(p => packetHashes(p).forEach(h => out.add(h)));
    return out;
}

// Can the item's refs be used with this stage?
function refsFit(item, stage) {
    return !item.pages || (item.key === stage.key && item.src_pages === stage.pages);
}

// Reset every item of `hash` whose refs don't fit `stage`. Returns the
// packet unchanged when nothing needed it, plus the labels reset.
function fitPacket(packet, hash, stage) {
    const bad = itemOrder(packet).filter(({ item }) =>
        item.kind === 'file' && item.hash === hash && !refsFit(item, stage));
    if (!bad.length) return { packet, reset: [] };
    const next = clone(packet);
    const ids = new Set(bad.map(e => e.item.id));
    next.sections.forEach(sec => {
        sec.items = sec.items.map(item => {
            if (!ids.has(item.id)) return item;
            const copy = Object.assign({}, item, { pages: null });
            delete copy.key;
            delete copy.src_pages;
            return copy;
        });
    });
    return { packet: next, reset: bad.map(e => e.item.label) };
}

// Bind `hash` to a stage the server returned ({stage_id, pages, key, bytes,
// name, type, sizes}). Applies the fit rule to the packet and to every snapshot in
// past and future, so no reachable state holds refs that don't fit. Not an
// undo step. Returns {state, release, reset}: release is the old stage id
// if the hash was bound to another stage, reset the labels whose edits were
// dropped (for one toast).
function bindStage(state, hash, stage) {
    const old = state.table[hash];
    const release = old && old.stage_id && old.stage_id !== stage.stage_id ? [old.stage_id] : [];
    const table = setRow(state.table, hash, {
        stage_id: stage.stage_id, key: stage.key, pages: stage.pages, bytes: stage.bytes,
        name: stage.name || (old && old.name) || '', type: stage.type || (old && old.type) || '',
        status: 'ready', reason: '',
    });
    // Each page's size for its number; an answer without them (an
    // entry staged before the server sent sizes) leaves the row without, and its pages show
    // no number.
    const sizes = cleanSizes(stage.sizes, stage.pages);
    if (sizes) table[hash].sizes = sizes;
    else delete table[hash].sizes;
    const now = fitPacket(state.packet, hash, stage);
    const reset = now.reset.slice();
    const fitAll = list => list.map(p => {
        const r = fitPacket(p, hash, stage);
        return r.packet;
    });
    return {
        state: { packet: now.packet, past: fitAll(state.past), future: fitAll(state.future), table },
        release,
        reset,
    };
}

// Stage ids the server says are gone: their rows turn expired. Items keep
// their places, labels and refs.
function expireStages(state, stageIds) {
    const gone = new Set(stageIds);
    let table = state.table;
    Object.keys(table).forEach(hash => {
        if (table[hash].stage_id && gone.has(table[hash].stage_id)) {
            table = setRow(table, hash, { stage_id: null, status: 'expired', reason: '' });
        }
    });
    return table === state.table ? state : Object.assign({}, state, { table });
}

// ============================ Undo ========================================

// Record a change: push the current packet onto past (capped), clear
// future. A packet identical to the current one is no step at all.
function commit(state, packet) {
    if (packet === state.packet) return state;
    const past = state.past.concat([state.packet]);
    return Object.assign({}, state, {
        packet,
        past: past.length > UNDO_CAP ? past.slice(past.length - UNDO_CAP) : past,
        future: [],
    });
}

function undo(state) {
    if (!state.past.length) return state;
    return Object.assign({}, state, {
        packet: state.past[state.past.length - 1],
        past: state.past.slice(0, -1),
        future: [state.packet].concat(state.future),
    });
}

function redo(state) {
    if (!state.future.length) return state;
    return Object.assign({}, state, {
        packet: state.future[0],
        past: state.past.concat([state.packet]),
        future: state.future.slice(1),
    });
}

// Replace the packet without an undo step (live moves in grab mode; the
// drop commits the snapshot taken at pick-up).
function replacePacket(state, packet) {
    return packet === state.packet ? state : Object.assign({}, state, { packet });
}

// Grab-mode drop: one undo step from the packet at pick-up to now.
function commitFrom(state, snapshot) {
    if (snapshot === state.packet || JSON.stringify(snapshot) === JSON.stringify(state.packet)) {
        return replacePacket(state, snapshot);
    }
    return commit(Object.assign({}, state, { packet: snapshot }), state.packet);
}

// ============================ Holds =======================================

// After a change: rows whose hash no packet, past or future names any more
// are dropped, and their stages released. Returns {state, release, hashes}.
function releaseUnnamed(state) {
    const named = namedHashes(state);
    const release = [];
    const hashes = [];
    const table = {};
    Object.keys(state.table).forEach(hash => {
        if (named.has(hash)) { table[hash] = state.table[hash]; return; }
        hashes.push(hash);
        if (state.table[hash].stage_id) release.push(state.table[hash].stage_id);
    });
    if (!hashes.length) return { state, release, hashes };
    return { state: Object.assign({}, state, { table }), release, hashes };
}

// Stage ids this tab holds: the bound stage of every hash the packet, past
// or future names.
function keepIds(state) {
    const named = namedHashes(state);
    return Object.keys(state.table)
        .filter(hash => named.has(hash) && state.table[hash].stage_id)
        .map(hash => state.table[hash].stage_id);
}

// Quota relief: let go of every stage only the undo history names. Their
// rows turn expired; the snapshots stay, so undoing a removal brings back an
// expired card that restores by hash. Returns {state, release}.
function releaseUndoOnly(state) {
    const live = packetHashes(state.packet);
    const release = [];
    let table = state.table;
    Object.keys(table).forEach(hash => {
        if (live.has(hash) || !table[hash].stage_id) return;
        release.push(table[hash].stage_id);
        table = setRow(table, hash, { stage_id: null, status: 'expired', reason: '' });
    });
    return { state: release.length ? Object.assign({}, state, { table }) : state, release };
}

// Bytes and files this packet holds, for the quota message.
function heldBytes(state) {
    const named = namedHashes(state);
    let bytes = 0;
    let files = 0;
    Object.keys(state.table).forEach(hash => {
        const row = state.table[hash];
        if (named.has(hash) && row.stage_id) { bytes += row.bytes || 0; files++; }
    });
    return { bytes, files };
}

// Apply a /packet/hold answer: ids in gone turn expired.
function applyHold(state, answer) {
    return expireStages(state, (answer && answer.gone) || []);
}

// ============================ Paper =======================================

// Hashes whose bound row reads stale under the packet's paper.
function staleHashes(state) {
    return Object.keys(state.table).filter(hash =>
        rowStatus(state.table[hash], state.packet) === 'stale' && packetHashes(state.packet).has(hash));
}

// What changing to `paper` would do, for the options panel: how many files
// convert again and how many items with page edits on them may reset.
function paperImpact(state, paper) {
    const trial = Object.assign({}, state, { packet: setPaper(state.packet, paper) });
    const hashes = new Set(staleHashes(trial));
    const edited = itemOrder(state.packet).filter(({ item }) =>
        item.kind === 'file' && item.pages && hashes.has(item.hash)).length;
    return { files: hashes.size, edited };
}

// ============================ Page plan ===================================

// ---- The contents page ----
// Its length depends only on its row count: every row is one line,
// a title too wide is cut with an ellipsis, and each contents page holds
// CONTENTS_ROWS rows on either paper. pdf_ops/packet.py has the same number,
// pinned by tests/backend/test_packet_pipeline.py.
const CONTENTS_ROWS = 30;
const CONTENTS_HEADING = 'Contents';
const CONTENTS_HEADING_MORE = 'Contents, continued';

function contentsPageCount(rows) {
    return Math.max(1, Math.ceil(rows / CONTENTS_ROWS));
}

// The rows the contents page lists, by the page's heading rule, as the
// outline nests (pdf_ops/packet.py contents_rows): with more than one
// section, each planned section is a row and its files are indented under
// it; one section shows no heading, so its files alone are rows. Titles are
// as the PDF prints them (pdfText). Each row is {kind, id, title, label,
// index, indent, page}, page being its contents page (0-based).
function contentsRows(packet, plan) {
    const nested = sectionsOf(packet).length > 1;
    const rows = [];
    plan.entries.forEach(e => {
        if (e.kind === 'section' && !nested) return;
        rows.push({
            kind: e.kind, id: e.id, label: e.label, index: e.index,
            indent: e.kind === 'item' && nested,
            title: pdfText(e.title) || (e.kind === 'section' ? UNTITLED_SECTION : 'Untitled'),
            page: Math.floor(rows.length / CONTENTS_ROWS),
        });
    });
    return rows;
}


// The page plan: every physical page in order with its printed label, in
// the shape of the shared vectors (tests/fixtures/packet-plan.json), which
// pdf_ops/packet.py page_plan also runs. `counts` maps hash -> page count for
// ready rows (readyCounts); a file item whose hash has none gives no pages.
// `contentsPages` is the contents length when options.contents is on; left
// out, it is measured from the rows (contentsRows), as the build measures it.
// Returns
//   pages:    [{kind, label, print, section?, item?, hash?, src?, rot?, index?}]
//             kind is cover | contents | pad | divider | file | blank; label
//             is the number or null for front matter. File and blank pages
//             also carry `index`, the page's place in its item, for the page
//             script (the vectors don't list it).
//   entries:  [{kind: 'section', id, title, label, index}
//              | {kind: 'item', id, section, title, label, index}], each
//             planned section and each file item that gives a page, index
//             being the 0-based physical page it links to.
//   total:    physical page count.
//   sections: {id: {first, label}} and items: {id: {first, last, label,
//             count}}, with 1-based physical pages, for the outline.
function pagePlan(packet, counts, contentsPages) {
    const o = Object.assign(defaultOptions(), packet.options || {});
    if (contentsPages == null) {
        // The entries don't depend on the contents length, so a plan with
        // one contents page gives the rows that measure it.
        const first = planPages(packet, counts, 1, o);
        if (!o.contents) return first;
        const n = contentsPageCount(contentsRows(packet, first).length);
        return n === 1 ? first : planPages(packet, counts, n, o);
    }
    return planPages(packet, counts, contentsPages, o);
}

function planPages(packet, counts, contentsPages, o) {
    const pages = [];
    const pad = () => pages.push({ kind: 'pad' });
    const toOdd = () => { if (o.recto_starts && pages.length % 2 === 1) pad(); };

    // Sections in the plan, each with its pages, before anything is placed.
    const planned = [];
    sectionsOf(packet).forEach(sec => {
        const body = [];
        sec.items.forEach(item => {
            if (item.kind === 'blank') {
                body.push({ kind: 'blank', section: sec.id, item: item.id, index: 0 });
                return;
            }
            itemRefs(item, counts || {}).forEach((ref, index) => body.push({
                kind: 'file', section: sec.id, item: item.id,
                hash: item.hash, src: ref.src, rot: ref.rot || 0, index,
            }));
        });
        if (body.length) planned.push({ sec, body });
    });

    if (packet.cover) pages.push({ kind: 'cover' });
    if (o.contents) {
        toOdd();
        const n = Math.max(1, contentsPages);
        for (let i = 0; i < n; i++) pages.push({ kind: 'contents' });
    }

    let bodyStart = null;
    const entries = [];
    planned.forEach(({ sec, body }) => {
        toOdd();
        if (bodyStart === null) bodyStart = pages.length;
        entries.push({ kind: 'section', id: sec.id, title: sec.title || '', at: pages.length });
        if (sec.divider) pages.push({ kind: 'divider', section: sec.id });
        const seen = new Set();
        body.forEach(p => {
            const item = sec.items.find(it => it.id === p.item);
            if (p.kind === 'file' && !seen.has(p.item)) {
                seen.add(p.item);
                entries.push({ kind: 'item', id: p.item, section: sec.id, title: item.label, at: pages.length });
            }
            pages.push(p);
        });
    });

    const start = Number.isFinite(Number(o.start_number)) && Number(o.start_number) >= 1 ? Number(o.start_number) : 1;
    pages.forEach((p, i) => {
        p.label = bodyStart !== null && i >= bodyStart ? start + (i - bodyStart) : null;
        const generated = p.kind === 'divider' || p.kind === 'pad';
        p.print = !!(o.page_numbers && p.label !== null && (!generated || o.number_generated));
    });
    const outEntries = entries.map(e => {
        const out = e.kind === 'section'
            ? { kind: 'section', id: e.id, title: e.title }
            : { kind: 'item', id: e.id, section: e.section, title: e.title };
        out.label = pages[e.at].label;
        out.index = e.at;
        return out;
    });

    const sections = {};
    const items = {};
    pages.forEach((p, i) => {
        const physical = i + 1;
        if (p.section && !sections[p.section]) sections[p.section] = { first: physical, label: p.label };
        if (p.item) {
            if (!items[p.item]) items[p.item] = { first: physical, last: physical, label: p.label, count: 0 };
            items[p.item].last = physical;
            items[p.item].count++;
        }
    });
    return { pages, entries: outEntries, total: pages.length, sections, items };
}

// ======================= Page numbers on the images =======================
// Every
// image of a packet page shows its number exactly when the build stamps
// one, with the plan's label, where the stamp puts it. The place is in PDF
// points of the page as displayed; its size comes from the stage answer's
// `sizes`, never from an image.

const NUMBER_BASELINE = 30;   // pt above the bottom edge
const NUMBER_INSET = 50;      // pt in from the left or right edge
const NUMBER_SIZE = 10;       // Helvetica, pt
const PAPER_POINTS = { letter: [612, 792], a4: [595.276, 841.89] };

// Where a page number goes on a page shown `width` points wide:
// {x, y, align}. pdf_ops/merge.py _number_xy is the same rule, and both
// run the placement vectors in tests/fixtures/packet-plan.json.
function numberPlacement(position, width) {
    if (position === 'bottom-left') return { x: NUMBER_INSET, y: NUMBER_BASELINE, align: 'left' };
    if (position === 'bottom-center') return { x: width / 2, y: NUMBER_BASELINE, align: 'center' };
    return { x: width - NUMBER_INSET, y: NUMBER_BASELINE, align: 'left' };
}

// A stage answer's `sizes`, checked: runs [count, crop_w, crop_h, rotate,
// media_w, media_h] whose counts add up to `pages`. Anything else is null,
// and its pages show no number.
function cleanSizes(sizes, pages) {
    if (!Array.isArray(sizes) || !Number.isInteger(pages) || pages < 1 || sizes.length > pages) return null;
    let total = 0;
    for (const run of sizes) {
        if (!Array.isArray(run) || run.length !== 6
            || !run.every(n => typeof n === 'number' && Number.isFinite(n))) return null;
        const [count, cw, ch, rot, mw, mh] = run;
        if (!Number.isInteger(count) || count < 1 || !Number.isInteger(rot) || rot < 0 || rot >= 360) return null;
        if (!(cw > 0 && ch > 0 && mw > 0 && mh > 0)) return null;
        total += count;
    }
    return total === pages ? sizes.map(run => run.slice()) : null;
}

// Source page `src` of a row: {cw, ch, rot, mw, mh}, or null when the row
// has no sizes (staged before the server sent them) or the page is past them.
function sourceSize(row, src) {
    if (!row || !Array.isArray(row.sizes)) return null;
    let at = 0;
    for (const [count, cw, ch, rot, mw, mh] of row.sizes) {
        if (src < at + count) return { cw, ch, rot, mw, mh };
        at += count;
    }
    return null;
}

// The stamp's quarter-turn test (pdf_ops/packet.py _stamp_upright): the
// total rotation modulo 360, and only 90 or 270 swap width and height.
function quarterTurn(rotation) {
    const r = ((rotation % 360) + 360) % 360;
    return r === 90 || r === 270;
}

// Every planned page's size as displayed, in points, as the build makes it
// (blank and pad pages included). One entry per plan page:
//   file:  {w, h, image: [w, h], turn} or null. `image` is the size the
//          server's render shows (the visible box with the page's own
//          /Rotate); `turn` is the user's rotation, applied in the browser;
//          w and h are after both.
//   blank: the mediabox and total rotation of the nearest earlier file or
//          blank page, or the packet's paper, portrait, with none before it.
//   pad:   the page just before it, whatever its kind.
//   cover, contents, divider: the packet's paper, portrait.
// Null when the size isn't known: a row without sizes, or a blank or pad
// copying such a page.
function pageGeometry(packet, table, plan) {
    const paper = PAPER_POINTS[(packet.options && packet.options.paper)] || PAPER_POINTS.letter;
    const sheet = (media, rotation) => {
        const [w, h] = quarterTurn(rotation) ? [media[1], media[0]] : media;
        return { w, h, media, rotation };
    };
    const out = [];
    let body;   // undefined: no body page yet; null: one of unknown size
    plan.pages.forEach((p, i) => {
        let geo = null;
        if (p.kind === 'file') {
            const s = sourceSize(table && table[p.hash], p.src);
            if (s) {
                const rotation = s.rot + (p.rot || 0);
                const crop = quarterTurn(rotation) ? [s.ch, s.cw] : [s.cw, s.ch];
                geo = {
                    w: crop[0], h: crop[1], media: [s.mw, s.mh], rotation,
                    image: quarterTurn(s.rot) ? [s.ch, s.cw] : [s.cw, s.ch], turn: p.rot || 0,
                };
            }
            body = geo;
        } else if (p.kind === 'blank') {
            if (body === undefined) geo = sheet(paper, 0);
            else if (body) geo = sheet(body.media, body.rotation);
            body = geo;
        } else if (p.kind === 'pad') {
            const before = i > 0 ? out[i - 1] : sheet(paper, 0);
            geo = before ? sheet(before.media, before.rotation) : null;
        } else {
            geo = sheet(paper, 0);
        }
        out.push(geo);
    });
    return out;
}

// The number each planned page shows on its images: its label when the
// build stamps one (`print`) and its size is known, else null.
function shownNumbers(plan, geometry) {
    return plan.pages.map((p, i) => (p.print && geometry[i] ? p.label : null));
}

// ============================ Selection ===================================

// Shift-click: every key from the anchor to the target in view order,
// inclusive. Unknown anchor means just the target.
function rangeKeys(order, anchor, target) {
    const a = order.indexOf(anchor);
    const b = order.indexOf(target);
    if (b === -1) return [];
    if (a === -1) return [target];
    return order.slice(Math.min(a, b), Math.max(a, b) + 1);
}

// ============================ Identity ====================================

// SHA-256 of a file's bytes as lowercase hex. `subtle` is crypto.subtle; it
// needs a secure context (HTTPS or localhost).
async function sha256Hex(buffer, subtle) {
    const digest = await subtle.digest('SHA-256', buffer);
    return Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('');
}

// ============================ Drafts ======================================

function draftKey(tabId) {
    return DRAFT_PREFIX + tabId;
}

// What a draft keeps of the table: bound rows as they are, with their
// pages' sizes when they are whole; rows with no
// stage (waiting, uploading, failed) have lost their file with the page, so
// they come back expired and restore by hash.
function draftTable(table) {
    const out = {};
    Object.keys(table).forEach(hash => {
        const row = table[hash];
        out[hash] = row.stage_id
            ? { stage_id: row.stage_id, key: row.key, pages: row.pages, bytes: row.bytes, name: row.name, type: row.type, status: 'ready' }
            : { stage_id: null, key: row.key || '', pages: row.pages == null ? null : row.pages, bytes: row.bytes || 0, name: row.name || '', type: row.type || '', status: 'expired' };
        // The pages' sizes go with a bound row, checked again, since
        // a draft comes from storage.
        const sizes = row.stage_id ? cleanSizes(row.sizes, row.pages) : null;
        if (sizes) out[hash].sizes = sizes;
    });
    return out;
}

// Which sections are folded is kept beside the packet, never in it, so it
// is never sent to the server and never an undo step. Only ids of the
// packet's own sections are kept, in packet order.
function draftFolded(packet, folded) {
    if (!Array.isArray(folded)) return [];
    const want = new Set(folded.filter(id => typeof id === 'string' && /^s\d+$/.test(id)));
    return packet.sections.map(sec => sec.id).filter(id => want.has(id));
}

function serializeDraft(packet, table, now, folded) {
    return JSON.stringify({ v: 1, saved: now, packet, table: draftTable(table), folded: draftFolded(packet, folded) });
}

// A draft comes from storage, and its ids and rotations reach HTML
// attributes, so its shape is checked before use: section and item ids,
// item kinds, hashes, refs and the table's stage ids. A draft that fails
// (a later version's, or a damaged one) is not restored.
const HASH_RE = /^[0-9a-f]{64}$/;
const STAGE_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
function draftPacketOk(packet) {
    if (!packet || typeof packet !== 'object' || !Array.isArray(packet.sections)) return false;
    if (!packet.options || !PAPERS.includes(packet.options.paper)) return false;
    const cover = packet.cover;
    if (cover != null && (typeof cover !== 'object'
        || !COVER_FIELDS.every(k => cover[k] == null || typeof cover[k] === 'string'))) return false;
    const isCount = n => Number.isInteger(n) && n >= 0;
    return packet.sections.every(sec => sec && /^s\d+$/.test(sec.id) && Array.isArray(sec.items)
        && (sec.title == null || typeof sec.title === 'string')
        && (sec.divider == null || typeof sec.divider === 'boolean')
        && sec.items.every(item => {
            if (!item || !/^i\d+$/.test(item.id)) return false;
            if (item.kind === 'blank') return true;
            if (item.kind !== 'file' || !HASH_RE.test(item.hash) || typeof item.label !== 'string') return false;
            if (item.pages == null) return true;
            return Array.isArray(item.pages) && isCount(item.src_pages) && typeof item.key === 'string'
                && item.pages.every(r => r && isCount(r.src) && ROTATIONS.includes(r.rot));
        }));
}

// A draft's section and cover text as the page writes it: a missing or null
// title, divider or cover field becomes '' or false, since the server
// refuses null. draftPacketOk has checked the types.
function draftText(packet) {
    const next = clone(packet);
    next.sections.forEach(sec => {
        sec.title = cleanText(sec.title, TEXT_MAX.section);
        sec.divider = sec.divider === true;
    });
    if (next.cover != null) {
        const cover = {};
        COVER_FIELDS.forEach(k => { cover[k] = cleanText(next.cover[k], TEXT_MAX[k]); });
        next.cover = cover;
    }
    return next;
}

function parseDraft(text) {
    try {
        const d = JSON.parse(text);
        if (!d || d.v !== 1 || typeof d.saved !== 'number' || !draftPacketOk(d.packet)) return null;
        const rows = {};
        Object.keys(d.table || {}).forEach(hash => {
            const row = d.table[hash];
            if (!HASH_RE.test(hash) || !row || typeof row !== 'object') return;
            rows[hash] = STAGE_ID_RE.test(row.stage_id || '') ? row : Object.assign({}, row, { stage_id: null });
        });
        // A missing or malformed folded list restores with nothing folded;
        // it never stops the restore (drafts from before it have none).
        const packet = draftText(d.packet);
        return { saved: d.saved, packet, table: draftTable(rows), folded: draftFolded(packet, d.folded) };
    } catch (e) {
        return null;
    }
}

function saveDraft(storage, tabId, packet, table, now, folded) {
    try {
        storage.setItem(draftKey(tabId), serializeDraft(packet, table, now, folded));
        return true;
    } catch (e) {
        return false;
    }
}

function loadDraft(storage, tabId) {
    try {
        const text = storage.getItem(draftKey(tabId));
        return text == null ? null : parseDraft(text);
    } catch (e) {
        return null;
    }
}

// Every draft in storage, newest first: [{tabId, saved, draft}].
function listDrafts(storage) {
    const out = [];
    try {
        for (let i = 0; i < storage.length; i++) {
            const key = storage.key(i);
            if (!key || !key.startsWith(DRAFT_PREFIX)) continue;
            const draft = parseDraft(storage.getItem(key));
            out.push({ tabId: key.slice(DRAFT_PREFIX.length), saved: draft ? draft.saved : -1, draft });
        }
    } catch (e) {
        return [];
    }
    return out.sort((a, b) => b.saved - a.saved);
}

// Delete drafts last saved longer ago than maxAge, unreadable ones, and all
// but the `keep` newest. Returns the tab ids removed.
function pruneDrafts(storage, now, maxAge, keep) {
    const age = maxAge == null ? DRAFT_MAX_AGE_MS : maxAge;
    const limit = keep == null ? DRAFTS_KEPT : keep;
    const removed = [];
    listDrafts(storage).forEach((d, i) => {
        if (d.draft && now - d.saved <= age && i < limit) return;
        try {
            storage.removeItem(draftKey(d.tabId));
            removed.push(d.tabId);
        } catch (e) {
            // Storage refused; the next load tries again.
        }
    });
    return removed;
}

// The most recent draft of another tab, for "Restore your last packet?".
function latestDraft(storage, exceptTabId) {
    const found = listDrafts(storage).find(d => d.draft && d.tabId !== exceptTabId);
    return found || null;
}

// Restore a draft into a fresh state. The restoring tab keeps
// every stage in the draft's table, then lets go of those the packet doesn't
// name, in one POST /packet/hold. Returns {state, keep, release, folded}: keep is
// the stages the packet names, release the rest of the draft's stages. The
// two lists are disjoint, so the request means the same whichever order the
// server applies them in. The release matters on a reload of the same tab:
// the holder is the same, and the stages only the lost undo history named
// are still held by it and would otherwise sit outside quota relief's reach
// until their TTL. For another tab's draft it releases nothing. The answer's
// gone list then turns rows expired. folded is the draft's folded sections.
function restoreDraft(draft) {
    const named = packetHashes(draft.packet);
    const table = {};
    const release = [];
    Object.keys(draft.table).forEach(hash => {
        if (named.has(hash)) table[hash] = draft.table[hash];
        else if (draft.table[hash].stage_id) release.push(draft.table[hash].stage_id);
    });
    const state = { packet: draft.packet, past: [], future: [], table };
    return { state, keep: keepIds(state), release, folded: (draft.folded || []).slice() };
}

// A tab id, which the server uses as the stages' holder: 22 characters of
// the urlsafe alphabet.
function makeTabId(randomBytes) {
    const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';
    return Array.from(randomBytes.slice(0, 22), b => alphabet[b & 63]).join('');
}

function isTabId(value) {
    return typeof value === 'string' && /^[A-Za-z0-9_-]{22,32}$/.test(value);
}

// ============================ Exports =====================================
// The page script reads window.PacketModel; node:test requires the file.
const PacketModelApi = {
    UNDO_CAP, PAPERS, NUMBER_POSITIONS, STATUSES, DRAFT_PREFIX, DRAFTS_KEPT,
    DRAFT_MAX_AGE_MS, COVER_FIELDS, TEXT_MAX, UNTITLED_SECTION,
    clone, itemOrder, findItem, findSection, newItemIds, fileType, cleanText,
    PDF_BOX, pdfText, unprintable,
    defaultOptions, emptyPacket, emptyState,
    addFiles, insertGenerated, setCover, removeCover, setDivider, addDividers, sectionName,
    removeItems, clearPacket, duplicateItems, setLabel,
    moveItems, moveItem, addSection, renameSection, deleteSection, moveSection,
    setOption, toggleOption, setPaper,
    itemRefs, materialize, rotatePages, deletePages, duplicatePages, rotateItems, movePages,
    pageOrder, itemStepDest, pageStepDest, itemDestNear, pageDestNear, movedFirstIndex,
    keyParts, isPdfKey, rowStatus, readyCounts, setRow, packetHashes, namedHashes,
    refsFit, bindStage, expireStages,
    commit, undo, redo, replacePacket, commitFrom,
    releaseUnnamed, keepIds, releaseUndoOnly, heldBytes, applyHold,
    staleHashes, paperImpact,
    CONTENTS_ROWS, CONTENTS_HEADING, CONTENTS_HEADING_MORE, contentsPageCount, contentsRows,
    NUMBER_BASELINE, NUMBER_INSET, NUMBER_SIZE, PAPER_POINTS,
    numberPlacement, cleanSizes, sourceSize, quarterTurn, pageGeometry, shownNumbers,
    pagePlan, rangeKeys, sha256Hex,
    draftKey, serializeDraft, parseDraft, saveDraft, loadDraft, listDrafts, pruneDrafts,
    latestDraft, restoreDraft, makeTabId, isTabId,
};

if (typeof window !== 'undefined') window.PacketModel = PacketModelApi;

// ======================= CommonJS export guard ============================
if (typeof module !== 'undefined' && module.exports) {
    module.exports = PacketModelApi;
}
