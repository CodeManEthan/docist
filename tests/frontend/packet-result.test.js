'use strict';

// node:test for when the Packet Builder's Download belongs to the packet on
// screen (static/packet.js resultShown): only while the arrangement is the
// one that was built, so a change after a build never offers the old PDF.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const M = require(path.join(__dirname, '..', '..', 'static', 'packet-model.js'));
const C = require(path.join(__dirname, '..', '..', 'static', 'packet.js'));

test('no build, no download', () => {
    assert.equal(C.resultShown(null, M.emptyPacket()), false);
});

test('the download shows for the packet it was built from', () => {
    const built = M.emptyPacket();
    assert.equal(C.resultShown({ packet: built, filename: 'x.pdf' }, built), true);
});

test('any change after the build hides the download', () => {
    const built = M.emptyPacket();
    const changed = Object.assign({}, built, { options: Object.assign({}, built.options, { start: 7 }) });
    assert.equal(C.resultShown({ packet: built, filename: 'x.pdf' }, changed), false);
});
