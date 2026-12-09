// ---------------------------------------------------------------------------
// Docist walkthrough: a small panel that points at one element of one page at
// a time and says what it is. Nine steps across six pages; Next and Back load
// the next page when a step lives there.
//
// Loaded last in templates/_csrf_head.html (deferred) on every page. It
// declares one global, DocistWalkthrough; everything else lives inside its
// function scope, because the head scripts and each page's own scripts share
// one global scope.
//
// Nothing about the walkthrough leaves the browser. Three keys:
//   localStorage   docist.walkthrough.dismissed = "1"   "Don't show again"
//   sessionStorage docist.walkthrough.ended     = "1"   End, Done, Escape
//   sessionStorage docist.walkthrough.step      = "1".."9" while it runs
// It only points and explains: it never clicks, loads a file or sends a
// request.
//
// Pure functions first (unit-tested via node:test), then the browser wiring,
// which runs only when window and document exist, then the CommonJS export
// guard.
// ---------------------------------------------------------------------------

const DocistWalkthrough = (function () {
    'use strict';

    const KEY_DISMISSED = 'docist.walkthrough.dismissed';
    const KEY_ENDED = 'docist.walkthrough.ended';
    const KEY_STEP = 'docist.walkthrough.step';
    const KEY_ALLOW_AUTOMATED = 'docist.walkthrough.allowAutomated';
    const PARAM = 'walkthrough';
    const AGAIN = ' To see this again, use Walkthrough at the foot of any page.';

    const STEP9_TEXT = {
        guestLimit: "Without an account you get a daily allowance; this counter shows what's left today. A free account, once its email is verified, raises it and gives you API keys: Sign in is at the top." + AGAIN,
        guestNoLimit: 'You can use every tool without an account. A free account, once its email is verified, gives you API keys: sign in here.' + AGAIN,
        signedIn: "Account shows your plan and today's usage, and once your email is verified it holds your API keys." + AGAIN,
    };

    // The steps, in order. Each is one page and one element, marked in its
    // template with data-walkthrough="<key>". Step 9 rings one of two marks
    // (stepTarget picks); its text follows the element it rings (stepText).
    const STEPS = Object.freeze([
        { n: 1, path: '/', key: 'intro', title: 'Welcome to Docist',
          text: 'Docist is seven document tools and an API that run in your browser. This walkthrough shows each one in about a minute: use Next, or end it any time.' },
        { n: 2, path: '/', key: 'samples', title: 'Try it with sample files',
          text: 'No files to hand? This button loads a PDF, a Markdown note and a chart into Merge below, so you can try it for real.' },
        { n: 3, path: '/', key: 'merge', title: 'Merge',
          text: 'Drop documents and images here. Docist turns each into a PDF and merges them in your order, with page numbers if you want them. Files you add stay on this page only.' },
        { n: 4, path: '/packet', key: 'packet', title: 'Packet Builder',
          text: 'For a document with sections, a cover, a contents page, or pages in your own order. Add files of any kind, arrange their pages, build one PDF.' },
        { n: 5, path: '/convert', key: 'convert', title: 'Convert Files',
          text: 'Turn one file into another format: images, documents, spreadsheets and PDF. OCR reads the text out of an image.' },
        { n: 6, path: '/pages', key: 'pages', title: 'Page Tools',
          text: 'Work on the pages of one PDF: extract, remove, rotate, split, compress, or make a scan searchable with OCR.' },
        { n: 7, path: '/security', key: 'security', title: 'Watermark & Security',
          text: 'Stamp a watermark, header and footer text or Bates numbers, or add or remove a password. Print Prep and Export in the menu work the same way: one PDF in, one file back.' },
        { n: 8, path: '/api', key: 'api', title: 'REST API',
          text: 'Every one-file tool is also an HTTP endpoint: send a file and the result comes back in the response. The Packet Builder is browser-only.' },
        { n: 9, path: '/api', key: 'allowance', altKey: 'account', title: 'Your allowance',
          text: STEP9_TEXT.guestLimit },
    ].map(Object.freeze));

    const TOTAL = STEPS.length;

    // ============================ Pure functions ==========================

    function stepAt(n) {
        return Number.isInteger(n) && n >= 1 && n <= TOTAL ? STEPS[n - 1] : null;
    }

    function stepsOnPage(path) {
        return STEPS.filter((s) => s.path === path).map((s) => s.n);
    }

    // A stored step value as a step number, or null.
    function parseStep(value) {
        const text = value === null || value === undefined ? '' : String(value);
        if (!/^[1-9][0-9]*$/.test(text)) return null;
        const n = Number(text);
        return n <= TOTAL ? n : null;
    }

    // True for a browser that says it is automated or headless.
    function isAutomated(nav) {
        if (!nav) return false;
        return nav.webdriver === true || /\bHeadless/.test(String(nav.userAgent || ''));
    }

    // Whether the walkthrough opens by itself. ctx: {path, param (the raw
    // walkthrough query value, or null), dismissed, ended, step (stored step
    // or null), storageOk, automated, allowAutomated}.
    function shouldAutoOpen(ctx) {
        if (!ctx || ctx.path !== '/') return false;
        if (ctx.param !== null && ctx.param !== undefined) return false;
        if (ctx.dismissed || ctx.ended) return false;
        if (ctx.step !== null && ctx.step !== undefined) return false;
        if (!ctx.storageOk) return false;
        if (ctx.automated && !ctx.allowAutomated) return false;
        return true;
    }

    // The step to show on `path` for a walkthrough running at `stored`: the
    // highest step on this page at or below it, else the lowest step on this
    // page; null when the page has no step or nothing is stored.
    function stepForPage(stored, path) {
        const n = parseStep(stored);
        if (n === null) return null;
        const here = stepsOnPage(path);
        if (!here.length) return null;
        const below = here.filter((m) => m <= n);
        return below.length ? below[below.length - 1] : here[0];
    }

    // The walkthrough query value as the step it starts on this page, or
    // null: "start" on / is step 1; a step number counts only on its page.
    function parseStartParam(value, path) {
        if (value === null || value === undefined) return null;
        const text = String(value);
        if (text === 'start') return path === '/' ? 1 : null;
        if (!/^[1-9]$/.test(text)) return null;
        const step = stepAt(Number(text));
        return step && step.path === path ? step.n : null;
    }

    // The data-walkthrough key step n rings. ctx: {signedIn, hasUsage}.
    function stepTarget(n, ctx) {
        const step = stepAt(n);
        if (!step) return null;
        if (n !== TOTAL) return step.key;
        const c = ctx || {};
        return !c.signedIn && c.hasUsage ? step.key : step.altKey;
    }

    function stepText(n, ctx) {
        const step = stepAt(n);
        if (!step) return '';
        if (n !== TOTAL) return step.text;
        const c = ctx || {};
        if (c.signedIn) return STEP9_TEXT.signedIn;
        return c.hasUsage ? STEP9_TEXT.guestLimit : STEP9_TEXT.guestNoLimit;
    }

    function countText(n) {
        return n + ' of ' + TOTAL;
    }

    // The merge page's steps say '/'. It is served at /merge as well, and
    // when the landing page has / (the nav's data-merge-home), only there.
    const MERGE_PATH = '/merge';

    // The step path a page at `pathname` stands for, given where the merge
    // page lives (`mergeHome`, '/' unless the landing page has /).
    function pageKey(pathname, mergeHome) {
        const home = mergeHome || '/';
        if (pathname === MERGE_PATH || pathname === home) return '/';
        if (pathname === '/') return '';   // the landing page: no steps
        return pathname;
    }

    // The URL that shows step n on its own page.
    function stepUrl(n, mergeHome) {
        const step = stepAt(n);
        if (!step) return null;
        const where = step.path === '/' ? (mergeHome || '/') : step.path;
        return where + '?' + PARAM + '=' + n;
    }

    // `search` (a location.search string) without the walkthrough parameter.
    function searchWithout(search) {
        const params = new URLSearchParams(search || '');
        params.delete(PARAM);
        const rest = params.toString();
        return rest ? '?' + rest : '';
    }

    // ---- Storage guards: blocked site data and some private modes throw ----

    function storeOf(win, name) {
        try { return win[name] || null; } catch (e) { return null; }
    }

    function readKey(store, key) {
        if (!store) return null;
        try { return store.getItem(key); } catch (e) { return null; }
    }

    function writeKey(store, key, value) {
        if (!store) return false;
        try { store.setItem(key, value); return true; } catch (e) { return false; }
    }

    function removeKey(store, key) {
        if (!store) return;
        try { store.removeItem(key); } catch (e) { /* nothing to clear */ }
    }

    // True when both stores read and write.
    function storageWorks(local, session) {
        const probe = 'docist.walkthrough.probe';
        for (const store of [local, session]) {
            if (!store) return false;
            try {
                store.setItem(probe, '1');
                const ok = store.getItem(probe) === '1';
                store.removeItem(probe);
                if (!ok) return false;
            } catch (e) {
                return false;
            }
        }
        return true;
    }

    // The first element whose box is not empty, or null.
    function firstWithBox(elements) {
        for (const el of elements || []) {
            if (!el || typeof el.getBoundingClientRect !== 'function') continue;
            const box = el.getBoundingClientRect();
            if (box.width > 0 && box.height > 0) return el;
        }
        return null;
    }

    // A window this short (a phone held sideways) has no room for the panel,
    // the Build bar and the step's target at once; the target wins there.
    const SHORT_VIEW = 500;

    // How far to lift the panel to clear a bar whose box is `box` in a window
    // `view` px tall: from the bar's top edge to the foot of the window, or 0
    // when the bar is out of sight or the window is short.
    function footLift(box, view) {
        if (view <= SHORT_VIEW) return 0;
        if (!box || box.height <= 0 || box.bottom <= 0 || box.top >= view) return 0;
        return Math.max(0, view - box.top);
    }

    // ============================ Browser wiring ==========================

    function install(win) {
        const doc = win.document;
        const local = storeOf(win, 'localStorage');
        const session = storeOf(win, 'sessionStorage');
        const navEl = doc.querySelector('nav.tool-nav');
        const mergeHome = (navEl && navEl.getAttribute('data-merge-home')) || '/';
        const path = pageKey(win.location.pathname, mergeHome);
        const SHEET_QUERY = '(max-width: 520px), (max-height: 500px)';

        let panel = null;
        let els = null;
        let live = null;
        let current = null;      // the step shown, or null
        let ringed = null;       // {el, margin} of the ringed element
        let startedBy = null;    // the start button that opened it, if any
        let swapWatch = null;    // MutationObserver on /packet
        let footWatch = null;    // ResizeObserver on .pk-footer

        function media(query) {
            return typeof win.matchMedia === 'function' && win.matchMedia(query).matches;
        }

        function context() {
            const nav = doc.querySelector('nav.tool-nav');
            return {
                signedIn: !!nav && nav.getAttribute('data-signed-in') === '1',
                hasUsage: !!doc.querySelector('.nav-usage'),
            };
        }

        function build() {
            if (panel) return;
            panel = doc.createElement('div');
            panel.id = 'walkthrough';
            panel.className = 'walkthrough-panel';
            panel.setAttribute('role', 'dialog');
            panel.setAttribute('aria-modal', 'false');
            panel.setAttribute('aria-labelledby', 'walkthroughTitle');
            panel.setAttribute('aria-describedby', 'walkthroughText');
            panel.hidden = true;
            panel.innerHTML =
                '<p class="walkthrough-count" id="walkthroughCount"></p>' +
                '<h2 class="walkthrough-title" id="walkthroughTitle" tabindex="-1"></h2>' +
                '<p class="walkthrough-text" id="walkthroughText"></p>' +
                '<div class="walkthrough-buttons">' +
                '<button type="button" class="walkthrough-btn" id="walkthroughBack">Back</button>' +
                '<button type="button" class="walkthrough-btn walkthrough-primary" id="walkthroughNext">Next</button>' +
                '<button type="button" class="walkthrough-btn walkthrough-quiet" id="walkthroughEnd">End walkthrough</button>' +
                '<button type="button" class="walkthrough-btn walkthrough-quiet" id="walkthroughDismiss">Don\'t show again</button>' +
                '</div>';
            doc.body.appendChild(panel);
            els = {
                count: panel.querySelector('#walkthroughCount'),
                title: panel.querySelector('#walkthroughTitle'),
                text: panel.querySelector('#walkthroughText'),
                back: panel.querySelector('#walkthroughBack'),
                next: panel.querySelector('#walkthroughNext'),
                end: panel.querySelector('#walkthroughEnd'),
                dismiss: panel.querySelector('#walkthroughDismiss'),
            };
            els.back.addEventListener('click', () => go(current - 1));
            els.next.addEventListener('click', () => {
                if (current === TOTAL) end();
                else go(current + 1);
            });
            els.end.addEventListener('click', end);
            els.dismiss.addEventListener('click', dismiss);
            // Escape ends it only from inside the panel; Escape anywhere else
            // on the page never reaches this listener.
            panel.addEventListener('keydown', (e) => {
                if (e.key !== 'Escape' || e.defaultPrevented) return;
                e.preventDefault();
                e.stopPropagation();
                end();
            });
        }

        // A polite live region, present before anything is announced.
        function buildLive() {
            live = doc.createElement('p');
            live.className = 'walkthrough-live';
            live.setAttribute('aria-live', 'polite');
            doc.body.appendChild(live);
        }

        function announce(text) {
            if (!live) return;
            live.textContent = '';
            win.setTimeout(() => { live.textContent = text; }, 150);
        }

        function unring() {
            if (!ringed) return;
            ringed.el.classList.remove('walkthrough-ring');
            ringed.el.style.scrollMarginTop = ringed.margin;
            ringed = null;
        }

        function ring(n) {
            unring();
            const key = stepTarget(n, context());
            const el = firstWithBox(doc.querySelectorAll('[data-walkthrough="' + key + '"]'));
            if (!el) return null;
            ringed = { el, margin: el.style.scrollMarginTop };
            el.classList.add('walkthrough-ring');
            return el;
        }

        function scrollTo(el) {
            // Clear of a sticky nav, and far enough down that the ring shows.
            const nav = doc.querySelector('nav.tool-nav');
            const sticky = nav && win.getComputedStyle(nav).position === 'sticky';
            el.style.scrollMarginTop = ((sticky ? nav.offsetHeight : 0) + 12) + 'px';
            el.scrollIntoView({
                block: media(SHEET_QUERY) ? 'start' : 'center',
                behavior: media('(prefers-reduced-motion: reduce)') ? 'auto' : 'smooth',
            });
        }

        // On /packet the panel sits above the sticky Build bar: lifted by the
        // distance from the bar's top edge to the foot of the window, which is
        // the bar's height once it sticks and more while a short page leaves
        // it higher up.
        function lift() {
            if (!panel) return;
            const foot = doc.querySelector('.pk-footer');
            const h = foot && current !== null ? footLift(foot.getBoundingClientRect(), win.innerHeight) : 0;
            panel.style.setProperty('--walkthrough-lift', Math.round(h) + 'px');
        }

        function watch(n) {
            unwatch();
            const foot = doc.querySelector('.pk-footer');
            if (foot && typeof win.ResizeObserver === 'function') {
                // The bar's own size, and the page around it, which moves the
                // bar when files are added or removed.
                footWatch = new win.ResizeObserver(lift);
                footWatch.observe(foot);
                if (foot.parentElement) footWatch.observe(foot.parentElement);
            }
            if (n === 4 && typeof win.MutationObserver === 'function') {
                const swap = [doc.getElementById('pkEmpty'), doc.getElementById('pkWork')].filter(Boolean);
                if (swap.length) {
                    swapWatch = new win.MutationObserver(() => {
                        if (current !== 4) return;
                        ring(4);
                        lift();
                    });
                    swap.forEach((el) => swapWatch.observe(el, { attributes: true, attributeFilter: ['hidden'] }));
                }
            }
        }

        function unwatch() {
            if (swapWatch) { swapWatch.disconnect(); swapWatch = null; }
            if (footWatch) { footWatch.disconnect(); footWatch = null; }
        }

        // Draw step n on this page. opts: {focus, scroll}.
        function draw(n, opts) {
            build();
            current = n;
            const step = stepAt(n);
            els.count.textContent = countText(n);
            els.title.textContent = step.title;
            els.text.textContent = stepText(n, context());
            els.back.disabled = n === 1;
            els.next.textContent = n === TOTAL ? 'Done' : 'Next';
            panel.hidden = false;
            const el = ring(n);
            watch(n);
            lift();
            if (el && opts.scroll) scrollTo(el);
            if (opts.focus) els.title.focus({ preventScroll: true });
        }

        // Next or Back: in place on this page, else load the step's page.
        function go(n) {
            const step = stepAt(n);
            if (!step) return;
            writeKey(session, KEY_STEP, String(n));
            if (step.path === path) draw(n, { focus: true, scroll: true });
            else win.location.assign(stepUrl(n, mergeHome));
        }

        // Hide the panel and drop the ring, leaving storage as it is.
        function hide() {
            current = null;
            unwatch();
            unring();
            if (panel) {
                panel.hidden = true;
                panel.style.removeProperty('--walkthrough-lift');
            }
            if (live) live.textContent = '';
        }

        // Close: clear the step, hide, and with `returnFocus` move focus back
        // to the start button that opened it, else to the page's h1.
        function close(returnFocus) {
            removeKey(session, KEY_STEP);
            const wasOpen = current !== null;
            hide();
            if (!wasOpen || !returnFocus) return;
            const back = startedBy && doc.body.contains(startedBy) && !startedBy.hidden ? startedBy : null;
            const h1 = doc.querySelector('h1');
            const to = back || h1;
            if (!to) return;
            if (to === h1 && !h1.hasAttribute('tabindex')) h1.setAttribute('tabindex', '-1');
            to.focus({ preventScroll: true });
        }

        function end() {
            writeKey(session, KEY_ENDED, '1');
            close(true);
            startedBy = null;
        }

        function dismiss() {
            writeKey(local, KEY_DISMISSED, '1');
            close(true);
            startedBy = null;
        }

        // An explicit start: step 1, neither flag read or changed.
        function start(from) {
            startedBy = from || null;
            writeKey(session, KEY_STEP, '1');
            draw(1, { focus: true, scroll: true });
        }

        function autoOpenIfDue(param) {
            const storageOk = storageWorks(local, session);
            const due = shouldAutoOpen({
                path,
                param,
                dismissed: readKey(local, KEY_DISMISSED) === '1',
                ended: readKey(session, KEY_ENDED) === '1',
                step: parseStep(readKey(session, KEY_STEP)),
                storageOk,
                automated: isAutomated(win.navigator),
                allowAutomated: readKey(local, KEY_ALLOW_AUTOMATED) === '1',
            });
            if (!due) return false;
            // An auto-opened step 1 stores no step and takes no focus.
            draw(1, { focus: false, scroll: false });
            announce('Walkthrough, ' + countText(1) + ': ' + STEPS[0].title);
            return true;
        }

        // What a fresh load of this page shows, minus any start parameter.
        function showForStorage(param) {
            const shown = stepForPage(readKey(session, KEY_STEP), path);
            if (shown !== null) {
                writeKey(session, KEY_STEP, String(shown));
                draw(shown, { focus: false, scroll: true });
                return;
            }
            autoOpenIfDue(param);
        }

        function wireStarts() {
            const btn = doc.getElementById('walkthroughBtn');
            if (btn) btn.hidden = false;
            if (path !== '/') return;
            doc.querySelectorAll('[data-walkthrough-start]').forEach((el) => {
                el.addEventListener('click', (e) => {
                    // A modified or middle click on the footer link keeps its
                    // usual meaning (a new tab or window).
                    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
                    e.preventDefault();
                    start(el.id === 'walkthroughBtn' ? el : null);
                });
            });
        }

        function onLoad() {
            buildLive();
            wireStarts();
            const params = new URLSearchParams(win.location.search);
            const param = params.has(PARAM) ? params.get(PARAM) : null;
            if (param !== null && win.history && typeof win.history.replaceState === 'function') {
                const url = win.location.pathname + searchWithout(win.location.search) + win.location.hash;
                try { win.history.replaceState(win.history.state, '', url); } catch (e) { /* the parameter stays */ }
            }
            const explicit = parseStartParam(param, path);
            if (explicit !== null) {
                writeKey(session, KEY_STEP, String(explicit));
                draw(explicit, { focus: true, scroll: true });
                return;
            }
            showForStorage(param);
        }

        // A page restored from the back/forward cache shows what a fresh
        // load of it would.
        win.addEventListener('pageshow', (e) => {
            if (!e.persisted) return;
            hide();
            showForStorage(null);
        });

        win.addEventListener('resize', lift);
        win.addEventListener('scroll', lift, { passive: true });

        // Deferred scripts run before DOMContentLoaded and before the page's
        // own deferred scripts (packet.js), so wait for it.
        if (doc.readyState === 'complete') onLoad();
        else doc.addEventListener('DOMContentLoaded', onLoad);
    }

    if (typeof window !== 'undefined' && typeof document !== 'undefined') {
        install(window);
    }

    return {
        KEY_DISMISSED,
        KEY_ENDED,
        KEY_STEP,
        KEY_ALLOW_AUTOMATED,
        STEPS,
        TOTAL,
        isAutomated,
        shouldAutoOpen,
        stepForPage,
        parseStartParam,
        stepTarget,
        stepText,
        countText,
        stepUrl,
        pageKey,
        searchWithout,
        parseStep,
        readKey,
        writeKey,
        removeKey,
        storageWorks,
        firstWithBox,
        footLift,
    };
}());

// ======================= CommonJS export guard ============================
if (typeof module !== 'undefined' && module.exports) {
    module.exports = DocistWalkthrough;
}
