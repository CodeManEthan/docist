'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const { uploadError, errorSummary } = require(
    path.join(__dirname, '..', '..', 'static', 'files.js'));

test('a refusal from the server is shown with the file name once', () => {
    assert.equal(uploadError('a.pdf', 400, { error: 'a.pdf: Docist has no tool for .exe.' }),
                 'a.pdf: Docist has no tool for .exe.');
    assert.equal(uploadError('a.pdf', 400, { error: 'Your Files page holds 50 files.' }),
                 'a.pdf: Your Files page holds 50 files.');
});

test('a refusal with no message still names the file', () => {
    assert.equal(uploadError('big.pdf', 413, null), 'big.pdf: this file is too large.');
    assert.equal(uploadError('x.pdf', 502, null), 'x.pdf: the upload failed (502). Try again.');
    assert.equal(uploadError('x.pdf', 500, { error: 42 }),
                 'x.pdf: the upload failed (500). Try again.');
});

test('the error line says when the other files went in', () => {
    assert.equal(errorSummary(['a: no.'], 1), 'a: no.');
    assert.equal(errorSummary(['a: no.', 'b: no.'], 2), 'a: no. b: no.');
    assert.equal(errorSummary(['a: no.'], 3),
                 'a: no. The other files were uploaded: reload the page to see them.');
});
