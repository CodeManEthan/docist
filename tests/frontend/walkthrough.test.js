'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const W = require(path.join(__dirname, '..', '..', 'static', 'walkthrough.js'));

const TOOL_PATHS = ['/', '/packet', '/convert', '/pages', '/print', '/export', '/security', '/api'];

// ---- The steps table ----

test('nine steps, in order, each a tool path, key, title and text', () => {
    assert.equal(W.STEPS.length, 9);
    assert.equal(W.TOTAL, 9);
    W.STEPS.forEach((step, i) => {
        assert.equal(step.n, i + 1);
        assert.ok(TOOL_PATHS.includes(step.path), step.path);
        assert.match(step.key, /^[a-z]+$/);
        assert.ok(step.title.length > 0);
        assert.ok(step.text.length > 0);
    });
    assert.deepEqual(W.STEPS.map((s) => s.path),
        ['/', '/', '/', '/packet', '/convert', '/pages', '/security', '/api', '/api']);
    assert.deepEqual(W.STEPS.map((s) => s.key),
        ['intro', 'samples', 'merge', 'packet', 'convert', 'pages', 'security', 'api', 'allowance']);
    assert.equal(W.STEPS[8].altKey, 'account');
    assert.deepEqual(W.STEPS.map((s) => s.title), [
        'Welcome to Docist', 'Try it with sample files', 'Merge', 'Packet Builder',
        'Convert Files', 'Page Tools', 'Watermark & Security', 'REST API', 'Your allowance',
    ]);
});

test('the table cannot be changed by a page script', () => {
    assert.ok(Object.isFrozen(W.STEPS));
    assert.ok(W.STEPS.every(Object.isFrozen));
});

test('the step texts are the final wording', () => {
    assert.equal(W.stepText(1), 'Docist is seven document tools and an API that run in your browser. This walkthrough shows each one in about a minute: use Next, or end it any time.');
    assert.equal(W.stepText(4), 'For a document with sections, a cover, a contents page, or pages in your own order. Add files of any kind, arrange their pages, build one PDF.');
    assert.equal(W.stepText(8), 'Every tool is also an HTTP endpoint, the Packet Builder included: send the files and the result comes back in the response.');
});

test('stepUrl and countText', () => {
    assert.equal(W.stepUrl(4), '/packet?walkthrough=4');
    assert.equal(W.stepUrl(1), '/?walkthrough=1');
    assert.equal(W.stepUrl(10), null);
    assert.equal(W.countText(3), '3 of 9');
});

// ---- isAutomated ----

const UA = {
    chrome: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    headless: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/131.0.0.0 Safari/537.36',
    firefox: 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0',
    safari: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1',
};

test('isAutomated: webdriver true, or a Headless user agent', () => {
    assert.equal(W.isAutomated({ webdriver: true, userAgent: UA.chrome }), true);
    assert.equal(W.isAutomated({ webdriver: false, userAgent: UA.headless }), true);
    assert.equal(W.isAutomated({ webdriver: false, userAgent: UA.chrome }), false);
    assert.equal(W.isAutomated({ webdriver: false, userAgent: UA.firefox }), false);
    assert.equal(W.isAutomated({ userAgent: UA.safari }), false);
    assert.equal(W.isAutomated(null), false);
});

// ---- shouldAutoOpen ----

function ctx(over) {
    return {
        path: '/', param: null, dismissed: false, ended: false, step: null,
        storageOk: true, automated: false, allowAutomated: false, ...over,
    };
}

test('shouldAutoOpen: on / with nothing set', () => {
    assert.equal(W.shouldAutoOpen(ctx()), true);
});

test('shouldAutoOpen: only on /', () => {
    for (const p of TOOL_PATHS.filter((x) => x !== '/').concat(['/account', '/login'])) {
        assert.equal(W.shouldAutoOpen(ctx({ path: p })), false, p);
    }
});

test('shouldAutoOpen: either flag keeps it shut', () => {
    assert.equal(W.shouldAutoOpen(ctx({ dismissed: true })), false);
    assert.equal(W.shouldAutoOpen(ctx({ ended: true })), false);
});

test('shouldAutoOpen: not while a step runs or a parameter is given', () => {
    assert.equal(W.shouldAutoOpen(ctx({ step: 3 })), false);
    assert.equal(W.shouldAutoOpen(ctx({ param: 'junk' })), false);
    assert.equal(W.shouldAutoOpen(ctx({ param: '' })), false);
});

test('shouldAutoOpen: not when storage fails', () => {
    assert.equal(W.shouldAutoOpen(ctx({ storageOk: false })), false);
});

test('shouldAutoOpen: an automated browser only with allowAutomated', () => {
    const webdriver = W.isAutomated({ webdriver: true, userAgent: UA.chrome });
    const headless = W.isAutomated({ webdriver: false, userAgent: UA.headless });
    assert.equal(W.shouldAutoOpen(ctx({ automated: webdriver })), false);
    assert.equal(W.shouldAutoOpen(ctx({ automated: headless })), false);
    assert.equal(W.shouldAutoOpen(ctx({ automated: headless, allowAutomated: true })), true);
    for (const ua of [UA.chrome, UA.firefox, UA.safari]) {
        assert.equal(W.shouldAutoOpen(ctx({ automated: W.isAutomated({ webdriver: false, userAgent: ua }) })), true, ua);
    }
});

// ---- stepForPage ----

test('stepForPage: Back from step 4 to / shows step 3', () => {
    assert.equal(W.stepForPage('4', '/'), 3);
});

test('stepForPage: jumping from step 2 to /api shows step 8', () => {
    assert.equal(W.stepForPage('2', '/api'), 8);
});

test('stepForPage: the stored step on its own page', () => {
    for (const step of W.STEPS) assert.equal(W.stepForPage(String(step.n), step.path), step.n);
});

test('stepForPage: the highest step on the page at or below the stored one', () => {
    assert.equal(W.stepForPage('9', '/'), 3);
    assert.equal(W.stepForPage('7', '/packet'), 4);
    assert.equal(W.stepForPage('5', '/security'), 7);
});

test('stepForPage: pages with no step, or nothing stored, show nothing', () => {
    for (const p of ['/print', '/export', '/account', '/login', '/signup']) {
        assert.equal(W.stepForPage('5', p), null, p);
    }
    assert.equal(W.stepForPage(null, '/'), null);
    assert.equal(W.stepForPage('junk', '/'), null);
    assert.equal(W.stepForPage('0', '/'), null);
    assert.equal(W.stepForPage('10', '/api'), null);
});

// ---- parseStartParam ----

test('parseStartParam: start on / is step 1, elsewhere ignored', () => {
    assert.equal(W.parseStartParam('start', '/'), 1);
    assert.equal(W.parseStartParam('start', '/convert'), null);
});

test('parseStartParam: 1..9 on their own page', () => {
    for (const step of W.STEPS) assert.equal(W.parseStartParam(String(step.n), step.path), step.n);
});

test('parseStartParam: out of range, junk, and a step on the wrong page', () => {
    for (const value of ['0', '10', '', ' 1', '1 ', '01', '1.0', 'Start', 'next', '-1', null, undefined]) {
        assert.equal(W.parseStartParam(value, '/'), null, String(value));
    }
    assert.equal(W.parseStartParam('4', '/'), null);
    assert.equal(W.parseStartParam('1', '/packet'), null);
    assert.equal(W.parseStartParam('8', '/print'), null);
});

// ---- Step 9 by visitor ----

const AGAIN = ' To see this again, use Walkthrough at the foot of any page.';

test('step 9: a guest with a daily limit gets the counter', () => {
    const c = { signedIn: false, hasUsage: true };
    assert.equal(W.stepTarget(9, c), 'allowance');
    assert.equal(W.stepText(9, c), "Without an account you get a daily allowance; this counter shows what's left today. A free account, once its email is verified, raises it and gives you API keys: Sign in is at the top." + AGAIN);
});

test('step 9: a guest with no limit gets Sign in', () => {
    const c = { signedIn: false, hasUsage: false };
    assert.equal(W.stepTarget(9, c), 'account');
    assert.equal(W.stepText(9, c), 'You can use every tool without an account. A free account, once its email is verified, gives you API keys: sign in here.' + AGAIN);
});

test('step 9: signed in, with or without a limit, gets Account', () => {
    for (const hasUsage of [true, false]) {
        const c = { signedIn: true, hasUsage };
        assert.equal(W.stepTarget(9, c), 'account');
        assert.equal(W.stepText(9, c), "Account shows your plan and today's usage, and once your email is verified it holds your API keys." + AGAIN);
    }
});

test('steps 1..8 ring their own key whoever visits', () => {
    for (const step of W.STEPS.slice(0, 8)) {
        for (const c of [{ signedIn: true, hasUsage: true }, { signedIn: false, hasUsage: false }]) {
            assert.equal(W.stepTarget(step.n, c), step.key);
            assert.equal(W.stepText(step.n, c), step.text);
        }
    }
    assert.equal(W.stepTarget(0, {}), null);
    assert.equal(W.stepText(10, {}), '');
});

// ---- The query string, storage guards, the target pick ----

test('searchWithout drops only the walkthrough parameter', () => {
    assert.equal(W.searchWithout('?walkthrough=start'), '');
    assert.equal(W.searchWithout('?a=1&walkthrough=3&b=2'), '?a=1&b=2');
    assert.equal(W.searchWithout(''), '');
});

function memoryStore() {
    const data = new Map();
    return {
        getItem: (k) => (data.has(k) ? data.get(k) : null),
        setItem: (k, v) => { data.set(k, String(v)); },
        removeItem: (k) => { data.delete(k); },
        data,
    };
}

function throwingStore() {
    const boom = () => { throw new Error('SecurityError'); };
    return { getItem: boom, setItem: boom, removeItem: boom };
}

test('storageWorks: both stores must read and write, and the probe is removed', () => {
    const a = memoryStore();
    const b = memoryStore();
    assert.equal(W.storageWorks(a, b), true);
    assert.equal(a.data.size + b.data.size, 0);
    assert.equal(W.storageWorks(a, throwingStore()), false);
    assert.equal(W.storageWorks(throwingStore(), b), false);
    assert.equal(W.storageWorks(null, b), false);
    const silent = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
    assert.equal(W.storageWorks(a, silent), false);
});

test('readKey, writeKey and removeKey never throw', () => {
    const bad = throwingStore();
    assert.equal(W.readKey(bad, W.KEY_STEP), null);
    assert.equal(W.writeKey(bad, W.KEY_STEP, '1'), false);
    assert.doesNotThrow(() => W.removeKey(bad, W.KEY_STEP));
    assert.equal(W.readKey(null, W.KEY_STEP), null);
    const ok = memoryStore();
    assert.equal(W.writeKey(ok, W.KEY_DISMISSED, '1'), true);
    assert.equal(W.readKey(ok, W.KEY_DISMISSED), '1');
    W.removeKey(ok, W.KEY_DISMISSED);
    assert.equal(W.readKey(ok, W.KEY_DISMISSED), null);
});

test('the three keys and the opt-in key', () => {
    assert.equal(W.KEY_DISMISSED, 'docist.walkthrough.dismissed');
    assert.equal(W.KEY_ENDED, 'docist.walkthrough.ended');
    assert.equal(W.KEY_STEP, 'docist.walkthrough.step');
    assert.equal(W.KEY_ALLOW_AUTOMATED, 'docist.walkthrough.allowAutomated');
});

test('firstWithBox: the first element whose box is not empty', () => {
    const box = (w, h, name) => ({ name, getBoundingClientRect: () => ({ width: w, height: h }) });
    assert.equal(W.firstWithBox([box(0, 0, 'hidden'), box(300, 120, 'shown')]).name, 'shown');
    assert.equal(W.firstWithBox([box(0, 10, 'a'), box(10, 0, 'b')]), null);
    assert.equal(W.firstWithBox([]), null);
});

// ---- Every key is marked in its page's template ----

const fs = require('node:fs');

const TEMPLATES = path.join(__dirname, '..', '..', 'templates');
const PAGE_TEMPLATE = {
    '/': 'index.html', '/packet': 'packet.html', '/convert': 'convert.html',
    '/pages': 'pages.html', '/security': 'security.html', '/api': 'api.html',
};

// A template with every partial it includes, recursively.
function templateSource(name, seen = new Set()) {
    if (seen.has(name)) return '';
    seen.add(name);
    const src = fs.readFileSync(path.join(TEMPLATES, name), 'utf8');
    const parts = [...src.matchAll(/\{%-?\s*include\s+["']([^"']+)["']/g)].map((m) => m[1]);
    return src + parts.map((p) => templateSource(p, seen)).join('');
}

test('every step key is marked in its page template or the partials it includes', () => {
    for (const step of W.STEPS) {
        const source = templateSource(PAGE_TEMPLATE[step.path]);
        for (const key of [step.key, step.altKey].filter(Boolean)) {
            assert.ok(source.includes(`data-walkthrough="${key}"`), `${step.path}: ${key}`);
        }
    }
});

test('the template check reads the nav, account and footer partials', () => {
    const source = templateSource('api.html');
    assert.ok(source.includes('class="tool-nav"'));
    assert.ok(source.includes('class="nav-usage"'));
    assert.ok(source.includes('class="site-footer"'));
});

test('footLift: clears the Build bar wherever it sits in the window', () => {
    const bar = (top, height) => ({ top, bottom: top + height, height });
    assert.equal(W.footLift(bar(830, 70), 900), 70);     // stuck to the bottom
    assert.equal(W.footLift(bar(624, 70), 900), 276);    // higher up on a short page
    assert.equal(W.footLift(bar(950, 70), 900), 0);      // below the window
    assert.equal(W.footLift(bar(-100, 70), 900), 0);     // scrolled past
    assert.equal(W.footLift(bar(500, 0), 900), 0);       // not shown
    assert.equal(W.footLift(null, 900), 0);
    // A short window (a phone held sideways) keeps the step's target in view.
    assert.equal(W.footLift(bar(320, 70), 390), 0);
    assert.equal(W.footLift(bar(430, 70), 500), 0);
    assert.equal(W.footLift(bar(431, 70), 501), 70);
});

// ---- The merge page's address: / unless the landing page has it ----

test('pageKey: the merge page is step path / wherever it is served', () => {
    // Landing page off: / and /merge are both the merge page.
    assert.equal(W.pageKey('/', '/'), '/');
    assert.equal(W.pageKey('/merge', '/'), '/');
    assert.equal(W.pageKey('/packet', '/'), '/packet');
    // Landing page on: /merge is the merge page and / has no steps.
    assert.equal(W.pageKey('/merge', '/merge'), '/');
    assert.equal(W.pageKey('/', '/merge'), '');
    assert.equal(W.pageKey('/api', '/merge'), '/api');
    assert.equal(W.pageKey('/merge', undefined), '/');
    assert.deepEqual(W.STEPS.filter((s) => s.path === W.pageKey('/', '/merge')), []);
});

test('stepUrl: the merge steps go to the merge page, the rest stay put', () => {
    assert.equal(W.stepUrl(3), '/?walkthrough=3');
    assert.equal(W.stepUrl(3, '/'), '/?walkthrough=3');
    assert.equal(W.stepUrl(1, '/merge'), '/merge?walkthrough=1');
    assert.equal(W.stepUrl(4, '/merge'), '/packet?walkthrough=4');
    assert.equal(W.stepUrl(9, '/merge'), '/api?walkthrough=9');
    assert.equal(W.stepUrl(0, '/merge'), null);
});

test('the walkthrough offers itself on /merge under both settings', () => {
    for (const home of ['/', '/merge']) {
        const ctx = {
            path: W.pageKey('/merge', home), param: null, dismissed: false, ended: false,
            step: null, storageOk: true, automated: false, allowAutomated: false,
        };
        assert.equal(W.shouldAutoOpen(ctx), true, home);
        assert.equal(W.shouldAutoOpen({ ...ctx, dismissed: true }), false, home);
        assert.equal(W.parseStartParam('start', W.pageKey('/merge', home)), 1, home);
    }
});

test('the landing page never auto-opens or starts the walkthrough', () => {
    const ctx = {
        path: W.pageKey('/', '/merge'), param: null, dismissed: false, ended: false,
        step: null, storageOk: true, automated: false, allowAutomated: false,
    };
    assert.equal(W.shouldAutoOpen(ctx), false);
    assert.equal(W.parseStartParam('start', W.pageKey('/', '/merge')), null);
    assert.equal(W.parseStartParam('3', W.pageKey('/', '/merge')), null);
    assert.equal(W.stepForPage('3', W.pageKey('/', '/merge')), null);
});
