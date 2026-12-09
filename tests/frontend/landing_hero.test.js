'use strict';

// static/landing-hero.js: the landing hero's clip autoplays from its first
// frame, the empty Packet Builder. A visitor who prefers reduced motion gets
// it paused on its still poster (a frame with the files in order), with
// controls, never on the empty drop zone; the clip follows the setting when
// it changes. The script runs in a small fake page here.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', '..', 'static', 'landing-hero.js'), 'utf8');
const FIRST = '/static/hero/hero-clip-poster.jpg';
const STILL = '/static/hero/hero-clip-still.jpg';

function fakeVideo() {
    const attrs = new Map([['poster', FIRST], ['data-still-poster', STILL],
        ['autoplay', ''], ['data-hero-clip', '']]);
    return {
        attrs, autoplay: true, controls: false, paused: false, plays: 0,
        getAttribute: (name) => (attrs.has(name) ? attrs.get(name) : null),
        setAttribute: (name, value) => attrs.set(name, String(value)),
        hasAttribute: (name) => attrs.has(name),
        removeAttribute: (name) => attrs.delete(name),
        pause() { this.paused = true; },
        play() { this.paused = false; this.plays += 1; return Promise.resolve(); },
    };
}

// Run the script once per video, as each <figure> loads it right after its
// <video>, in one window whose reduced-motion preference starts as `reduce`.
function page(reduce, count = 1) {
    const listeners = [];
    const query = {
        matches: reduce,
        addEventListener: (type, fn) => listeners.push(fn),
    };
    const videos = Array.from({ length: count }, fakeVideo);
    const window = { matchMedia: () => query };
    const document = { querySelectorAll: () => videos, currentScript: null };
    window.document = document;
    const context = vm.createContext({ window, document });
    for (const video of videos) {
        document.currentScript = { parentNode: { querySelector: () => video } };
        vm.runInContext(SOURCE, context);
    }
    return {
        videos,
        listeners,
        set(value) { query.matches = value; listeners.forEach((fn) => fn()); },
    };
}

test('with reduced motion the clip is paused on the still poster, with controls', () => {
    const { videos: [video] } = page(true);
    assert.equal(video.getAttribute('poster'), STILL);
    assert.notEqual(video.getAttribute('poster'), FIRST);
    assert.equal(video.hasAttribute('autoplay'), false);
    assert.equal(video.autoplay, false);
    assert.equal(video.paused, true);
    assert.equal(video.controls, true);
});

test('with motion allowed the clip keeps its first-frame poster and autoplays', () => {
    const { videos: [video] } = page(false);
    assert.equal(video.getAttribute('poster'), FIRST);
    assert.equal(video.hasAttribute('autoplay'), true);
    assert.equal(video.controls, false);
    assert.equal(video.paused, false);
});

test('the clip follows the setting when it changes, both ways', () => {
    const p = page(false);
    const [video] = p.videos;
    p.set(true);
    assert.equal(video.getAttribute('poster'), STILL);
    assert.equal(video.controls, true);
    assert.equal(video.paused, true);
    p.set(false);
    assert.equal(video.getAttribute('poster'), FIRST);
    assert.equal(video.controls, false);
    assert.equal(video.plays, 1);
});

test('one listener serves every clip on the page (the preview page has several)', () => {
    const p = page(false, 3);
    assert.equal(p.listeners.length, 1);
    p.set(true);
    for (const video of p.videos) {
        assert.equal(video.getAttribute('poster'), STILL);
        assert.equal(video.controls, true);
    }
});
