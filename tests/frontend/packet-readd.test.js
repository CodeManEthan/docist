'use strict';

// node:test for the Packet Builder's build errors after a Re-add
// (static/packet.js clearBuildErrors): a refused build marks each card it
// names ("This file expired. Re-add it, then build again."), and a card
// whose file is added again loses that mark, while the others keep theirs.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const M = require(path.join(__dirname, '..', '..', 'static', 'packet-model.js'));
const C = require(path.join(__dirname, '..', '..', 'static', 'packet.js'));

const A = 'a'.repeat(64);
const B = 'b'.repeat(64);

function packetOf() {
    const p = M.emptyPacket();
    p.sections[0].items = [
        { id: 'i1', kind: 'file', hash: A, label: 'alpha.pdf', pages: null },
        { id: 'i2', kind: 'file', hash: B, label: 'bravo.pdf', pages: null },
        { id: 'i3', kind: 'file', hash: B, label: 'bravo.pdf', pages: null },
        { id: 'i4', kind: 'blank' },
    ];
    return p;
}

test('re-adding a file clears the build errors of every card of it', () => {
    const errors = new Map([['i1', 'expired'], ['i2', 'expired'], ['i3', 'stale']]);
    const left = C.clearBuildErrors(errors, packetOf(), [B]);
    assert.deepEqual(Array.from(left), [['i1', 'expired']]);
});

test('nothing re-added leaves the errors as they are', () => {
    const errors = new Map([['i1', 'expired']]);
    assert.deepEqual(Array.from(C.clearBuildErrors(errors, packetOf(), [])), [['i1', 'expired']]);
});
