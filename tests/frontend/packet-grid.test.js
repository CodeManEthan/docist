'use strict';

// node:test for the Packet Builder grid view's pure functions in
// static/packet.js: section colours, where a drag or a desktop drop lands
// in the grid, and keyboard row moves.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const M = require(path.join(__dirname, '..', '..', 'static', 'packet-model.js'));
const C = require(path.join(__dirname, '..', '..', 'static', 'packet.js'));

// ---- Helpers ----

// A packet from a compact spec: [{files: n, divider, folded}] per section.
let fileSeq = 0;
function packetOf(spec, extra) {
    const p = M.emptyPacket();
    p.sections = spec.map((sec, s) => ({
        id: 's' + (s + 1),
        title: 'Section ' + (s + 1),
        divider: !!sec.divider,
        items: Array.from({ length: sec.files }, () => ({ id: 'i' + (++fileSeq), kind: 'file', hash: 'a'.repeat(64), label: 'f.pdf', pages: null })),
    }));
    if (extra && extra.cover) p.cover = { title: 'Cover' };
    return p;
}

// The grid as drawn during a drag of `moved` (a set of item ids): cover and
// contents first, then each section's divider, its files (or its folded
// tile, or its empty tile), and the end tile. A section the drag empties
// shows its reserve empty tile. Returns the cells and, for each section,
// how many of its items stay.
function drawCells(packet, opts) {
    const o = opts || {};
    const moved = o.moved || new Set();
    const folded = o.folded || new Set();
    const cells = [];
    if (o.cover) cells.push({ kind: 'gen' });
    if (o.contents) cells.push({ kind: 'gen' });
    packet.sections.forEach(sec => {
        // A folded section is one tile, its divider inside the fold. An
        // empty section folds too: the page draws its folded tile.
        if (folded.has(sec.id)) {
            cells.push({ kind: 'folded', section: sec.id, count: sec.items.length });
            return;
        }
        if (sec.divider) cells.push({ kind: 'divider', section: sec.id });
        const stay = sec.items.filter(it => !moved.has(it.id));
        stay.forEach((it, index) => cells.push({ kind: 'file', section: sec.id, index, id: it.id }));
        if (!stay.length) cells.push({ kind: 'empty', section: sec.id });
    });
    cells.push({ kind: 'end' });
    return cells;
}

const TARGET = new Set(['file', 'divider', 'empty', 'folded']);

// Every (gap, side) a drag can reach: leaning on a target cell from either
// side (passing after the last target cell is the same as leaning after it).
function reachable(cells) {
    const out = [];
    cells.forEach((cell, i) => {
        if (!TARGET.has(cell.kind)) return;
        out.push({ q: i, side: 'before' }, { q: i + 1, side: 'after' });
    });
    return out;
}

// A small deterministic generator, so a failure names a reproducible case.
function rng(seed) {
    let s = seed >>> 0;
    return () => {
        s = (s * 1664525 + 1013904223) >>> 0;
        return s / 4294967296;
    };
}

const PATTERNS = [
    { files: 0 }, { files: 0, divider: true },
    { files: 1 }, { files: 1, divider: true },
    { files: 3 }, { files: 3, divider: true },
    { files: 2, folded: true }, { files: 3, divider: true, folded: true },
    { files: 0, folded: true },
];

function* generatedGrids() {
    const rand = rng(7);
    for (let n = 1; n <= 4; n++) {
        for (let k = 0; k < 60; k++) {
            const spec = Array.from({ length: n }, () => PATTERNS[Math.floor(rand() * PATTERNS.length)]);
            const cover = rand() < 0.5;
            const contents = rand() < 0.5;
            const packet = packetOf(spec, { cover });
            const folded = new Set(spec.map((sec, s) => (sec.folded ? 's' + (s + 1) : null)).filter(Boolean));
            yield { packet, folded, cover, contents, spec };
        }
    }
}

// Each single drawn file, and each open section's whole run of files.
function movedSets(packet, folded) {
    const out = [];
    packet.sections.forEach(sec => {
        if (folded.has(sec.id)) return;
        sec.items.forEach(it => out.push(new Set([it.id])));
        if (sec.items.length > 1) out.push(new Set(sec.items.map(it => it.id)));
    });
    return out;
}

function staying(packet, sectionId, moved) {
    return packet.sections.find(s => s.id === sectionId).items.filter(it => !moved.has(it.id)).length;
}

// ---- sectionColour ----

function luminance(hex) {
    const v = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
        .map(c => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
    return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2];
}

function contrast(a, b) {
    const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
}

test('a section takes its colour from its id, wrapping after eight', () => {
    assert.equal(C.SECTION_COLOURS.length, 8);
    assert.equal(C.sectionColour('s1').name, 'amber');
    assert.equal(C.sectionColour('s2').name, 'cornflower');
    assert.equal(C.sectionColour('s3').name, 'mint');
    assert.equal(C.sectionColour('s8').name, 'sand');
    assert.equal(C.sectionColour('s9').name, 'amber', 's9 wraps to the first colour');
    assert.equal(C.sectionColour('s17').colour, C.sectionColour('s1').colour);
    assert.ok(C.sectionColour('bogus'), 'an odd id still gets a colour');
});

test('every section colour reads on the page and its tab text reads on it', () => {
    const page = '#07070a';
    for (const c of C.SECTION_COLOURS) {
        assert.ok(contrast(c.colour, page) >= 3, c.name + ' on the page: ' + contrast(c.colour, page).toFixed(2));
        assert.ok(contrast(c.text, c.colour) >= 4.5, c.name + ' tab text: ' + contrast(c.text, c.colour).toFixed(2));
    }
});

test('no section colour is red, the colour that marks selection and failures', () => {
    for (const c of C.SECTION_COLOURS) {
        const [r, g, b] = [1, 3, 5].map(i => parseInt(c.colour.slice(i, i + 2), 16) / 255);
        const max = Math.max(r, g, b);
        const min = Math.min(r, g, b);
        let hue = 0;
        if (max !== min) {
            if (max === r) hue = (60 * ((g - b) / (max - min)) + 360) % 360;
            else if (max === g) hue = 60 * ((b - r) / (max - min)) + 120;
            else hue = 60 * ((r - g) / (max - min)) + 240;
        }
        assert.ok(hue > 30 && hue < 330, c.name + ' hue ' + hue.toFixed(0));
    }
});

// ---- gridSlot, case by case ----

const f = (section, index) => ({ kind: 'file', section, index });

test('gridSlot: within a section, before or after any file', () => {
    const cells = [f('s1', 0), f('s1', 1), f('s1', 2), { kind: 'end' }];
    assert.deepEqual(C.gridSlot(cells, 1, 'after'), { slot: { section: 's1', index: 1 }, open: null });
    assert.deepEqual(C.gridSlot(cells, 1, 'before'), { slot: { section: 's1', index: 1 }, open: null });
    assert.deepEqual(C.gridSlot(cells, 0, 'before'), { slot: { section: 's1', index: 0 }, open: null });
    assert.deepEqual(C.gridSlot(cells, 3, 'after'), { slot: { section: 's1', index: 3 }, open: null });
});

test('gridSlot: the gap at a section boundary holds two places', () => {
    const cells = [f('s1', 0), f('s1', 1), f('s2', 0), f('s2', 1), { kind: 'end' }];
    assert.deepEqual(C.gridSlot(cells, 2, 'after').slot, { section: 's1', index: 2 }, 'after the last file: the end of its section');
    assert.deepEqual(C.gridSlot(cells, 2, 'before').slot, { section: 's2', index: 0 }, 'before the first file: the start of its section');
});

test('gridSlot: after a divider is its section start, before it the section before', () => {
    const cells = [{ kind: 'gen' }, { kind: 'divider', section: 's1' }, f('s1', 0),
        { kind: 'divider', section: 's2' }, f('s2', 0), { kind: 'end' }];
    assert.deepEqual(C.gridSlot(cells, 2, 'after').slot, { section: 's1', index: 0 });
    assert.deepEqual(C.gridSlot(cells, 3, 'before').slot, { section: 's1', index: 1 }, 'before a divider: the end of the section before');
    assert.deepEqual(C.gridSlot(cells, 4, 'after').slot, { section: 's2', index: 0 });
    assert.equal(C.gridSlot(cells, 1, 'before'), null, "before the first section's divider: refused");
    assert.equal(C.gridSlot(cells, 1, 'after'), null, 'leaning after the cover, the divider offers nothing either');
});

test('gridSlot: either side of an empty tile is its section start', () => {
    const cells = [f('s1', 0), { kind: 'empty', section: 's2' }, f('s3', 0), { kind: 'end' }];
    assert.deepEqual(C.gridSlot(cells, 1, 'before').slot, { section: 's2', index: 0 });
    assert.deepEqual(C.gridSlot(cells, 2, 'after').slot, { section: 's2', index: 0 });
    assert.deepEqual(C.gridSlot(cells, 1, 'after').slot, { section: 's1', index: 1 }, 'leaning on the file before it keeps its section');
});

test('gridSlot: before and after a folded tile are its start and end, and it opens', () => {
    const cells = [f('s1', 0), { kind: 'folded', section: 's2', count: 5 }, f('s3', 0), { kind: 'end' }];
    assert.deepEqual(C.gridSlot(cells, 1, 'before'), { slot: { section: 's2', index: 0 }, open: 's2' });
    assert.deepEqual(C.gridSlot(cells, 2, 'after'), { slot: { section: 's2', index: 5 }, open: 's2' });
});

test('gridSlot: a generated tile or the end leaned on passes to the other side', () => {
    const cells = [{ kind: 'gen' }, { kind: 'gen' }, f('s1', 0), f('s1', 1), { kind: 'end' }];
    assert.deepEqual(C.gridSlot(cells, 2, 'after').slot, { section: 's1', index: 0 }, 'after the contents tile');
    assert.deepEqual(C.gridSlot(cells, 4, 'before').slot, { section: 's1', index: 2 }, 'before the end tile');
    assert.equal(C.gridSlot(cells, 1, 'after'), null, 'between the cover and contents tiles nothing offers');
});

// ---- gridSlot, sweeps ----

test('gridSlot sweep: every section is reachable from every moved set', () => {
    let checked = 0;
    for (const g of generatedGrids()) {
        for (const moved of movedSets(g.packet, g.folded)) {
            const cells = drawCells(g.packet, { moved, folded: g.folded, cover: g.cover, contents: g.contents });
            const reached = new Set();
            for (const { q, side } of reachable(cells)) {
                const hit = C.gridSlot(cells, q, side);
                if (hit) reached.add(hit.slot.section);
            }
            for (const sec of g.packet.sections) {
                assert.ok(reached.has(sec.id), JSON.stringify(g.spec) + ': ' + sec.id + ' unreachable');
            }
            checked++;
        }
    }
    assert.ok(checked > 500, 'swept ' + checked + ' drags');
});

test('gridSlot sweep: only the gap before the first divider is refused, and every slot is real', () => {
    for (const g of generatedGrids()) {
        for (const moved of movedSets(g.packet, g.folded)) {
            const cells = drawCells(g.packet, { moved, folded: g.folded, cover: g.cover, contents: g.contents });
            const firstSection = cells.findIndex(c => TARGET.has(c.kind));
            for (const { q, side } of reachable(cells)) {
                const hit = C.gridSlot(cells, q, side);
                const label = JSON.stringify(g.spec) + ' q' + q + ' ' + side;
                if (!hit) {
                    assert.equal(q, firstSection, label + ' refused');
                    assert.equal(cells[q].kind, 'divider', label + ' refused');
                    continue;
                }
                const sec = g.packet.sections.find(s => s.id === hit.slot.section);
                assert.ok(sec, label + ' names a section');
                const n = g.folded.has(sec.id) ? sec.items.length : staying(g.packet, sec.id, moved);
                assert.ok(hit.slot.index >= 0 && hit.slot.index <= n, label + ' index ' + hit.slot.index + ' of ' + n);
                assert.equal(hit.open, g.folded.has(sec.id) ? sec.id : null, label + ' opens only a folded section');
            }
        }
    }
});

test('gridSlot sweep: a drop back where the files were changes nothing', () => {
    for (const g of generatedGrids()) {
        for (const moved of movedSets(g.packet, g.folded)) {
            const all = drawCells(g.packet, { folded: g.folded, cover: g.cover, contents: g.contents });
            const home = all.findIndex(c => c.kind === 'file' && moved.has(c.id));
            const section = all[home].section;
            const q = all.slice(0, home).length;
            const cells = drawCells(g.packet, { moved, folded: g.folded, cover: g.cover, contents: g.contents });
            const own = { section, index: all[home].index };
            const leans = [];
            if (cells[q - 1] && cells[q - 1].section === section && cells[q - 1].kind !== 'divider') leans.push('after');
            if (cells[q] && cells[q].section === section) leans.push('before');
            if (cells[q - 1] && cells[q - 1].kind === 'divider' && cells[q - 1].section === section) leans.push('after');
            assert.ok(leans.length, JSON.stringify(g.spec) + ': a neighbour of its own section');
            for (const side of leans) {
                const hit = C.gridSlot(cells, q, side);
                assert.deepEqual(hit.slot, own, JSON.stringify(g.spec) + ' ' + side);
                assert.equal(M.moveItems(g.packet, [...moved], hit.slot), g.packet, 'the same packet comes back');
            }
        }
    }
});

test('gridSlot: a trailing empty section is reached from the section before it', () => {
    const cells = [f('s1', 0), f('s1', 1), { kind: 'empty', section: 's2' }, { kind: 'end' }];
    assert.deepEqual(C.gridSlot(cells, 2, 'before').slot, { section: 's2', index: 0 }, 'leaning before the empty tile');
    assert.deepEqual(C.gridSlot(cells, 3, 'after').slot, { section: 's2', index: 0 }, 'leaning after it, or past the last target cell');
    assert.deepEqual(C.gridSlot(cells, 2, 'after').slot, { section: 's1', index: 2 }, "A's end, leaning after A2");
});

// ---- gridGap: from the grid's children to gridSlot's gap ----

// The grid's children during a drag of `moved`, with every moved tile left
// where it was drawn (as MultiDrag leaves the other ticked tiles) and each
// open section's reserve empty tile at the end of its run, shown only when
// the section draws no file that stays. Each child is {drawn, cell}: drawn
// is gridGap's 'target', 'cell' or null, and cell is its gridSlot cell.
function drawChildren(packet, opts) {
    const o = opts || {};
    const moved = o.moved || new Set();
    const folded = o.folded || new Set();
    const kids = [];
    const cell = (drawn, c) => kids.push({ drawn, cell: c });
    if (o.cover) cell('cell', { kind: 'gen' });
    if (o.contents) cell('cell', { kind: 'gen' });
    packet.sections.forEach(sec => {
        if (folded.has(sec.id)) {
            cell('target', { kind: 'folded', section: sec.id, count: sec.items.length });
            return;
        }
        if (sec.divider) cell('target', { kind: 'divider', section: sec.id });
        let index = 0;
        sec.items.forEach(it => {
            if (moved.has(it.id)) cell(null, { kind: 'moved', section: sec.id, id: it.id });
            else cell('target', { kind: 'file', section: sec.id, index: index++, id: it.id });
        });
        cell(index ? null : 'target', { kind: 'empty', section: sec.id });
    });
    cell('cell', { kind: 'end' });
    return kids;
}

// Where SortableJS puts the placeholder beside child k, worked out on the
// children themselves: the gap it lands in among the drawn cells, and the
// cell it leans on, if that child is one.
function placeholderGap(kids, k, after) {
    const at = after ? k + 1 : k;
    const q = kids.slice(0, at).filter(c => c.drawn).length;
    return { q, beside: kids[k].drawn ? kids[k].cell : null };
}

test('gridGap: beside a cell, the gap on that side of it', () => {
    const drawn = ['cell', 'target', null, 'target', 'cell'];
    assert.deepEqual(C.gridGap(drawn, 1, false), { q: 1, side: 'before' });
    assert.deepEqual(C.gridGap(drawn, 1, true), { q: 2, side: 'after' });
    assert.deepEqual(C.gridGap(drawn, 3, false), { q: 2, side: 'before' }, 'the moved child before it is not counted');
    assert.deepEqual(C.gridGap(drawn, 3, true), { q: 3, side: 'after' });
});

test('gridGap: the grid itself is after the last target cell', () => {
    assert.deepEqual(C.gridGap(['cell', 'target', 'target', null, 'cell'], -1, true), { q: 3, side: 'after' });
    assert.equal(C.gridGap(['cell', null, 'cell'], -1, true), null, 'no target cell drawn');
});

test('gridGap: beside a ticked tile left drawn, the gap that tile sits in', () => {
    // Application: Resume, Cover letter, Transcript, References, Portfolio
    // with Resume, Transcript and Portfolio ticked and Resume dragged; then
    // Supporting documents (2 files) and Signatures (a divider, 1 file).
    const p = packetOf([{ files: 5 }, { files: 2 }, { files: 1, divider: true }], { cover: true });
    const a = p.sections[0].items;
    const moved = new Set([a[0].id, a[2].id, a[4].id]);
    const kids = drawChildren(p, { moved, cover: true });
    const cells = kids.filter(c => c.drawn).map(c => c.cell);
    const drawn = kids.map(c => c.drawn);
    const transcript = kids.findIndex(c => c.cell.id === a[2].id);
    const slot = (k, after) => {
        const gap = C.gridGap(drawn, k, after);
        return C.gridSlot(cells, gap.q, gap.side).slot;
    };
    // Passing over Transcript from its left puts the placeholder after it,
    // between Cover letter and References: Application, after Cover letter.
    assert.deepEqual(slot(transcript, true), { section: 's1', index: 1 });
    assert.deepEqual(slot(transcript, false), { section: 's1', index: 1 });
    // Portfolio, the last of Application: after it leans on References
    // (Application's end), before it on the next section's first file.
    const portfolio = kids.findIndex(c => c.cell.id === a[4].id);
    assert.deepEqual(slot(portfolio, true), { section: 's1', index: 2 });
    assert.deepEqual(slot(portfolio, false), { section: 's2', index: 0 });
    // Resume, the first cell after the cover.
    const resume = kids.findIndex(c => c.cell.id === a[0].id);
    assert.deepEqual(slot(resume, false), { section: 's1', index: 0 });
    // The last section's end is only reached past the last target cell.
    assert.deepEqual(C.gridSlot(cells, C.gridGap(drawn, -1, true).q, 'after').slot, { section: 's3', index: 1 });
});

test('gridGap sweep: the gap is the placeholder\'s among the cells, wherever moved tiles are drawn', () => {
    let checked = 0;
    for (const g of generatedGrids()) {
        // Multi-drags: each section's whole run, and the first and last
        // drawn files of the packet together.
        const open = g.packet.sections.filter(s => !g.folded.has(s.id)).flatMap(s => s.items.map(it => it.id));
        const sets = movedSets(g.packet, g.folded).filter(s => s.size > 1);
        if (open.length > 1) sets.push(new Set([open[0], open[open.length - 1]]));
        for (const moved of sets) {
            const opts = { moved, folded: g.folded, cover: g.cover, contents: g.contents };
            const kids = drawChildren(g.packet, opts);
            const cells = kids.filter(c => c.drawn).map(c => c.cell);
            assert.deepEqual(cells.map(c => c.kind), drawCells(g.packet, opts).map(c => c.kind), 'the drawn cells are the cells');
            const drawn = kids.map(c => c.drawn);
            const firstSection = cells.findIndex(c => TARGET.has(c.kind));
            kids.forEach((kid, k) => {
                if (kid.drawn === 'cell') return;
                for (const after of [false, true]) {
                    const label = JSON.stringify(g.spec) + ' child ' + k + (after ? ' after' : ' before');
                    const gap = C.gridGap(drawn, k, after);
                    const want = placeholderGap(kids, k, after);
                    assert.equal(gap.q, want.q, label + ': the placeholder\'s gap');
                    if (want.beside) assert.equal(after ? cells[gap.q - 1] : cells[gap.q], want.beside, label + ': leans on the cell it is beside');
                    const hit = C.gridSlot(cells, gap.q, gap.side);
                    if (!hit) {
                        assert.equal(gap.q, firstSection, label + ' refused');
                        continue;
                    }
                    const near = [cells[gap.q - 1], cells[gap.q]].filter(Boolean).map(c => c.section);
                    assert.ok(near.includes(hit.slot.section), label + ': lands in a section beside the gap, not ' + hit.slot.section);
                }
                checked++;
            });
        }
    }
    assert.ok(checked > 1000, 'swept ' + checked + ' children');
});

// ---- gridDropTarget ----

// Four columns of 100 px with 26 px gaps, rows 150 px tall with 44 px gaps.
function boxed(cells) {
    return cells.map((c, i) => {
        const col = i % 4;
        const row = Math.floor(i / 4);
        const left = col * 126;
        const top = row * 194;
        return Object.assign({ left, right: left + 100, top, bottom: top + 150 }, c);
    });
}

function dropGrid() {
    return boxed([
        { kind: 'gen' }, { kind: 'divider', section: 's1' }, f('s1', 0), f('s1', 1),
        f('s1', 2), { kind: 'empty', section: 's2' }, { kind: 'folded', section: 's3', count: 4 }, { kind: 'divider', section: 's4' },
        f('s4', 0), { kind: 'end' },
    ]);
}

test('gridDropTarget: every point places the drop and shows a finite bar', () => {
    const cells = dropGrid();
    const sections = new Set(['s1', 's2', 's3', 's4']);
    for (let x = -200; x < 800; x += 7) {
        for (let y = -200; y < 800; y += 7) {
            const r = C.gridDropTarget(x, y, cells);
            const label = x + ',' + y;
            assert.ok(r.slot && sections.has(r.slot.section), label + ' places the drop');
            assert.ok(Number.isFinite(r.bar.x) && Number.isFinite(r.bar.top) && Number.isFinite(r.bar.bottom), label + ' bar');
            if (r.bar.top === cells[0].top) assert.ok(r.bar.x > cells[0].right, label + ' never before the cover');
            if (r.bar.top === cells[9].top) assert.ok(r.bar.x < cells[9].left, label + ' never after the end tile');
        }
    }
});

test('gridDropTarget: the points that matter land where a person expects', () => {
    const cells = dropGrid();
    const at = (x, y) => C.gridDropTarget(x, y, cells);
    assert.deepEqual(at(50, 75).slot, { section: 's1', index: 0 }, 'on the cover: the first section start, after its divider');
    assert.deepEqual(at(-100, -100).slot, { section: 's1', index: 0 }, 'above and left of everything');
    assert.deepEqual(at(140, 75).slot, { section: 's1', index: 0 }, "left half of the first divider: after it, since before it can't take a drop");
    assert.deepEqual(at(270, 75).slot, { section: 's1', index: 0 }, 'left half of the first file');
    assert.deepEqual(at(330, 75).slot, { section: 's1', index: 1 }, 'right half of the first file');
    assert.deepEqual(at(700, 75).slot, { section: 's1', index: 2 }, 'right of the first row: after its last cell');
    assert.deepEqual(at(160, 260).slot, { section: 's2', index: 0 }, 'on the empty tile');
    assert.deepEqual(at(270, 280), { slot: { section: 's3', index: 0 }, open: 's3', bar: at(270, 280).bar }, 'left half of the folded tile');
    assert.deepEqual(at(330, 280).slot, { section: 's3', index: 4 }, 'right half of the folded tile');
    assert.deepEqual(at(390, 260).slot, { section: 's3', index: 4 }, 'left half of a later divider: the section before');
    assert.deepEqual(at(150, 450).slot, { section: 's4', index: 1 }, 'on the end tile: after the last file');
    assert.deepEqual(at(700, 900).slot, { section: 's4', index: 1 }, 'below and right of everything');
    assert.deepEqual(at(-50, 900).slot, { section: 's4', index: 0 }, 'below everything, left: before the last row\'s first file');
});

test('gridDropTarget: the bar stands in the gap, as tall as the row', () => {
    const cells = dropGrid();
    const r = C.gridDropTarget(330, 75, cells);
    assert.deepEqual(r.bar, { x: 365, top: 0, bottom: 150 }, 'half a gap after the first file');
    const s = C.gridDropTarget(160, 260, cells);
    assert.equal(s.bar.top, 194);
    assert.equal(s.bar.bottom, 344);
});

test('gridDropTarget: an empty grid places nothing', () => {
    assert.deepEqual(C.gridDropTarget(10, 10, []), { slot: null, open: null, bar: null });
    assert.deepEqual(C.gridDropTarget(10, 10, boxed([{ kind: 'gen' }, { kind: 'end' }])), { slot: null, open: null, bar: null });
});

// ---- gridRowDest ----

test('gridRowDest: one row down and up inside a section', () => {
    const cells = [f('s1', 0), f('s1', 1), f('s1', 2), f('s1', 3), f('s1', 4), f('s1', 5), f('s1', 6), { kind: 'end' }];
    assert.deepEqual(C.gridRowDest(cells, 0, 3, 1).slot, { section: 's1', index: 3 }, 'down: straight below');
    assert.deepEqual(C.gridRowDest(cells, 4, 3, -1).slot, { section: 's1', index: 1 }, 'up: straight above');
    assert.deepEqual(C.gridRowDest(cells, 1, 3, -1).slot, { section: 's1', index: 0 }, 'up from the first row clamps to the first cell');
    assert.equal(C.gridRowDest(cells, 0, 3, -1), null, 'already at the first cell');
    assert.equal(C.gridRowDest(cells, 6, 3, 1), null, 'already at the last cell');
    assert.deepEqual(C.gridRowDest(cells, 5, 3, 1).slot, { section: 's1', index: 6 }, 'a short last row clamps to the last cell');
});

test('gridRowDest: across a section boundary the tile takes the new section', () => {
    const cells = [f('s1', 0), f('s1', 1), f('s1', 2), f('s2', 0), f('s2', 1), f('s2', 2), { kind: 'end' }];
    assert.deepEqual(C.gridRowDest(cells, 1, 3, 1).slot, { section: 's2', index: 2 }, 'down from s1 into s2, after the file below');
    assert.deepEqual(C.gridRowDest(cells, 4, 3, -1).slot, { section: 's1', index: 1 }, 'up from s2 into s1, before the file above');
    assert.deepEqual(C.gridRowDest(cells, 3, 3, -1).slot, { section: 's1', index: 0 });
});

test('gridRowDest: a folded tile counts as one cell', () => {
    const cells = [f('s1', 0), f('s1', 1), { kind: 'folded', section: 's2', count: 9 }, f('s3', 0), f('s3', 1), { kind: 'end' }];
    assert.deepEqual(C.gridRowDest(cells, 0, 2, 1), { slot: { section: 's2', index: 9 }, open: 's2' }, 'down onto the folded tile: its end');
    assert.deepEqual(C.gridRowDest(cells, 4, 2, -1), { slot: { section: 's2', index: 0 }, open: 's2' }, 'up onto it: its start');
});

test("gridRowDest: up onto the first section's divider takes its start", () => {
    const cells = [{ kind: 'gen' }, { kind: 'divider', section: 's1' }, f('s1', 0), f('s1', 1), f('s1', 2), f('s1', 3), { kind: 'end' }];
    assert.deepEqual(C.gridRowDest(cells, 4, 3, -1).slot, { section: 's1', index: 0 }, 'clamped above the divider is still the start');
    assert.deepEqual(C.gridRowDest(cells, 5, 3, -1).slot, { section: 's1', index: 0 });
    assert.equal(C.gridRowDest(cells, 2, 3, -1), null, 'at the start already');
});

test('gridRowDest: one column moves one place, seven columns a long way', () => {
    const cells = [f('s1', 0), f('s1', 1), f('s1', 2), f('s2', 0), f('s2', 1), { kind: 'end' }];
    assert.deepEqual(C.gridRowDest(cells, 1, 1, 1).slot, { section: 's1', index: 2 });
    assert.deepEqual(C.gridRowDest(cells, 2, 1, 1).slot, { section: 's2', index: 1 }, 'past the boundary into the next section');
    assert.deepEqual(C.gridRowDest(cells, 1, 1, -1).slot, { section: 's1', index: 0 });
    assert.equal(C.gridRowDest(cells, 0, 7, 1).slot.section, 's2', 'seven columns clamp to the last cell');
    assert.equal(C.gridRowDest(cells, 4, 7, -1).slot.section, 's1');
    assert.equal(C.gridRowDest(cells, 4, 7, 1), null, 'the last cell has no row below');
});

test('gridRowDest sweep: every row move names a real slot that changes the packet', () => {
    for (const g of generatedGrids()) {
        const cells = drawCells(g.packet, { folded: g.folded, cover: g.cover, contents: g.contents });
        cells.forEach((cell, from) => {
            if (cell.kind !== 'file') return;
            for (const cols of [1, 3, 7]) {
                for (const dir of [-1, 1]) {
                    const hit = C.gridRowDest(cells, from, cols, dir);
                    if (!hit) continue;
                    const label = JSON.stringify(g.spec) + ' from ' + from + ' cols ' + cols + ' dir ' + dir;
                    assert.ok(g.packet.sections.some(s => s.id === hit.slot.section), label);
                    assert.notEqual(M.moveItems(g.packet, [cell.id], hit.slot), g.packet, label + ' moves the file');
                }
            }
        });
    }
});

// ---- gridSectionDest ----

// The grid as drawn while folded section `id` is dragged: every section in
// `folded` and `id` drawn folded, then `id`'s tile taken out.
function sectionDragCells(packet, id, opts) {
    const o = opts || {};
    const folded = new Set(o.folded || []);
    folded.add(id);
    return drawCells(packet, { folded, cover: o.cover, contents: o.contents }).filter(c => !(c.kind === 'folded' && c.section === id));
}

test('gridSectionDest: first place before a first-section divider or empty tile', () => {
    const p = packetOf([{ files: 2, divider: true }, { files: 1 }, { files: 2 }]);
    const cells = sectionDragCells(p, 's3', { cover: true });
    // [cover][div s1][s1][s1][s2][end]
    assert.equal(C.gridSectionDest(cells, 1), 0, 'after the cover, before the divider');
    assert.equal(C.gridSectionDest(cells, 0), null, 'before the cover is never a place');
    assert.equal(C.gridSectionDest(cells, 2), null, 'between the divider and its files');
    const e = packetOf([{ files: 0 }, { files: 1 }, { files: 2 }]);
    const cellsE = sectionDragCells(e, 's3');
    // [empty s1][s2][end]
    assert.equal(cellsE[0].kind, 'empty');
    assert.equal(C.gridSectionDest(cellsE, 0), 0, 'before the first section\'s empty tile');
    assert.equal(C.gridSectionDest(cellsE, 1), 1, 'between the empty section and the next');
});

test('gridSectionDest: last place, between sections, and null inside one', () => {
    const p = packetOf([{ files: 2 }, { files: 3 }, { files: 1 }]);
    const cells = sectionDragCells(p, 's1', { cover: true, contents: true });
    // [cover][contents][s2 x3][s3][end]
    assert.equal(C.gridSectionDest(cells, 1), null, 'between the cover and contents');
    assert.equal(C.gridSectionDest(cells, 2), 0, 'first place, after the generated tiles');
    assert.equal(C.gridSectionDest(cells, 3), null, 'inside s2');
    assert.equal(C.gridSectionDest(cells, 4), null, 'inside s2');
    assert.equal(C.gridSectionDest(cells, 5), 1, 'between s2 and s3');
    assert.equal(C.gridSectionDest(cells, 6), 2, 'last place, before the end tile');
    assert.equal(C.gridSectionDest(cells, 7), null, 'after the end tile');
    assert.equal(C.gridSectionDest(cells, -1), null);
    assert.equal(C.gridSectionDest(cells, 8), null);
});

test('gridSectionDest: a drop back at its own boundary gives its own index', () => {
    const p = packetOf([{ files: 2 }, { files: 3 }, { files: 1 }]);
    const cells = sectionDragCells(p, 's2', { folded: ['s3'] });
    // [s1][s1][folded s3][end]
    assert.equal(C.gridSectionDest(cells, 2), 1);
    assert.equal(M.moveSection(p, 's2', 1), p, 'the packet object is unchanged');
    assert.equal(C.gridSectionDest(cells, 0), 0);
    assert.equal(C.gridSectionDest(cells, 3), 2);
    assert.deepEqual(M.moveSection(p, 's2', 2).sections.map(s => s.id), ['s1', 's3', 's2']);
});

test('gridSectionDest sweep: every place is reachable, and each lands where its gap is', () => {
    for (const g of generatedGrids()) {
        // One section shows no tab, so it never folds.
        if (g.packet.sections.length < 2) continue;
        const ids = g.packet.sections.map(s => s.id);
        ids.forEach(id => {
            const cells = sectionDragCells(g.packet, id, { folded: g.folded, cover: g.cover, contents: g.contents });
            const label = JSON.stringify(g.spec) + ' dragging ' + id;
            const got = new Set();
            const gaps = new Set(reachable(cells).map(r => r.q));
            for (let q = 0; q <= cells.length; q++) {
                const to = C.gridSectionDest(cells, q);
                if (to == null) continue;
                assert.ok(gaps.has(q), label + ': gap ' + q + ' is a place a drag can reach');
                got.add(to);
                // The sections drawn before the gap, then the dragged one,
                // then the rest.
                const before = [];
                cells.slice(0, q).forEach(c => { if (c.section && !before.includes(c.section)) before.push(c.section); });
                const want = before.concat([id], ids.filter(x => x !== id && !before.includes(x)));
                const moved = M.moveSection(g.packet, id, to);
                assert.deepEqual(moved.sections.map(s => s.id), want, label + ' gap ' + q);
                if (to === ids.indexOf(id)) assert.equal(moved, g.packet, label + ': back in place changes nothing');
            }
            assert.deepEqual(Array.from(got).sort(), ids.map((x, i) => i), label + ': every place');
        });
    }
});

// ---- The view and the tile size ----

test('the view opens on the list until a browser picks the grid', () => {
    assert.equal(C.DEFAULT_VIEW, 'list');
    assert.equal(C.storedView(null), 'list');
    assert.equal(C.storedView('nonsense'), 'list');
    assert.equal(C.storedView('grid'), 'grid');
    assert.equal(C.storedView('list'), 'list');
});

test('the tile size reads back clamped and stepped, with a smaller start on a narrow window', () => {
    assert.equal(C.tileSize(null, false), 180);
    assert.equal(C.tileSize(null, true), 110);
    assert.equal(C.tileSize('', false), 180);
    assert.equal(C.tileSize('abc', true), 110);
    assert.equal(C.tileSize('240', true), 240, 'a stored size wins on a narrow window too');
    assert.equal(C.tileSize('244', false), 240);
    assert.equal(C.tileSize('246', false), 250);
    assert.equal(C.tileSize('20', false), 110);
    assert.equal(C.tileSize('9000', false), 340);
});

test('thumbnails follow the pixels a column needs', () => {
    assert.equal(C.gridThumbWidth(120, 1), 160);
    assert.equal(C.gridThumbWidth(160, 1), 160);
    assert.equal(C.gridThumbWidth(161, 1), 320);
    assert.equal(C.gridThumbWidth(120, 2), 320, 'a high-density screen needs the larger image');
    assert.equal(C.gridThumbWidth(80, 2), 160);
    assert.equal(C.gridThumbWidth(150, undefined), 160);
});

test('the grid tracks give the column count and width', () => {
    assert.deepEqual(C.gridTracks('189px 189px 189px'), { cols: 3, width: 189 });
    assert.deepEqual(C.gridTracks('120.5px'), { cols: 1, width: 120.5 });
    assert.equal(C.gridTracks('none'), null);
    assert.equal(C.gridTracks(''), null);
});
