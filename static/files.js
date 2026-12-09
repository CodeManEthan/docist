// ---------------------------------------------------------------------------
// The /files page's upload form
//
// Without this script the form posts every chosen file in one request. With
// it, each file goes in a request of its own, so each one may be as large as
// the per-file limit the page states: csrf.js adds the X-CSRF-Token header to
// every fetch() and upload-limit.js refuses a body over the limit before it
// is sent. A file the server refuses is named in the page's error line; when
// every file went in, the page reloads to list them.
//
// Pure helpers first (unit-tested via node:test), then the browser wiring,
// then the CommonJS export guard for Node, as in the other static scripts.
// ---------------------------------------------------------------------------

// ============================ Pure functions ==============================

// The message for one file's failed upload, from the response status and its
// parsed JSON body (null when the body was not JSON).
function uploadError(name, status, body) {
    const said = body && typeof body.error === 'string' ? body.error : '';
    if (said) return said.indexOf(name) === -1 ? `${name}: ${said}` : said;
    if (status === 413) return `${name}: this file is too large.`;
    return `${name}: the upload failed (${status}). Try again.`;
}

// The page's error line after an upload in which `errors` of `tried` files
// failed: the errors, and a reminder that the others are already in.
function errorSummary(errors, tried) {
    const text = errors.join(' ');
    if (errors.length >= tried) return text;
    return `${text} The other files were uploaded: reload the page to see them.`;
}

// ============================ Browser wiring ==============================

async function uploadOne(file) {
    const form = new FormData();
    form.append('file', file, file.name);
    let response;
    try {
        response = await fetch('/files', {
            method: 'POST', body: form, headers: { Accept: 'application/json' },
        });
    } catch (e) {
        return `${file.name}: the upload didn't reach Docist. Check your connection and try again.`;
    }
    if (response.ok) return null;
    let body = null;
    try { body = await response.json(); } catch (e) { body = null; }
    return uploadError(file.name, response.status, body);
}

function installFilesForm() {
    const form = document.getElementById('files-upload');
    const errorLine = document.getElementById('files-error');
    if (!form || !errorLine || typeof fetch === 'undefined') return;
    form.addEventListener('submit', async (event) => {
        const input = form.querySelector('input[type="file"]');
        const chosen = input ? Array.from(input.files || []) : [];
        if (!chosen.length) return;
        event.preventDefault();
        const button = form.querySelector('button');
        if (button) button.disabled = true;
        const errors = [];
        for (const file of chosen) {
            const error = await uploadOne(file);
            if (error) errors.push(error);
        }
        if (errors.length) {
            errorLine.textContent = errorSummary(errors, chosen.length);
            errorLine.hidden = false;
            if (button) button.disabled = false;
            return;
        }
        window.location.reload();
    });
}

if (typeof window !== 'undefined' && typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', installFilesForm);
}

// ======================= CommonJS export guard ============================
if (typeof module !== 'undefined' && module.exports) {
    module.exports = { uploadError, errorSummary };
}
