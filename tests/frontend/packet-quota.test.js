'use strict';

// node:test for the Packet Builder's staging-limit card text
// (static/packet.js quotaMessage) when the limit reached is the number of
// files, not the bytes: the card names the files, never a byte limit the
// packet is nowhere near.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const C = require(path.join(__dirname, '..', '..', 'static', 'packet.js'));

const MIB = 1024 * 1024;

test('at the file limit with bytes to spare, the card names the files', () => {
    const body = {
        code: 'staging_quota', cap_bytes: 200 * MIB, cap_files: 100,
        holder_bytes: 2 * MIB, holder_files: 4, subject_bytes: 3 * MIB, subject_files: 100,
    };
    const text = C.quotaMessage(body);
    assert.equal(text, 'Over your staging limit of 100 files. This packet holds 4 files. '
        + 'Your other tabs, or other people on your network, hold 96 files. '
        + 'Close other Docist tabs or wait a while, then retry.');
    assert.doesNotMatch(text, /200 MB/);
});

test('over the byte limit, the card still names the bytes', () => {
    const body = {
        code: 'staging_quota', cap_bytes: 200 * MIB, cap_files: 100,
        holder_bytes: 180 * MIB, holder_files: 3, subject_bytes: 198 * MIB, subject_files: 5,
    };
    assert.match(C.quotaMessage(body), /^Over your staging limit of 200 MB\. This packet holds 180 MB\./);
});
