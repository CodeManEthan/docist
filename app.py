"""Docist — Flask bootstrap.

Configuration comes from environment variables (all optional; defaults suit
local development):

    DATABASE_URL                   SQLAlchemy URL (default: SQLite file
                                   instance/docist.db). Railway's postgres://
                                   URLs are accepted and normalized
    DOCIST_SECRET_KEY              signs sessions, anonymous IP hashes and
                                   result owner tags. REQUIRED in production;
                                   when unset it is persisted in
                                   instance/secret_key (random per process for
                                   in-memory SQLite)
    DOCIST_TRUSTED_PROXIES         reverse-proxy hops to trust for
                                   X-Forwarded-For/-Proto (default 2 when
                                   RAILWAY_ENVIRONMENT is set, else 0)
    DOCIST_LIMIT_ANON              daily operations for anonymous visitors and
                                   unverified accounts (default 10)
    DOCIST_LIMIT_FREE              daily operations for verified free accounts
                                   (default 50)
    DOCIST_LIMIT_PAID              daily operations for any other plan
                                   (default 0 = unlimited)
    DOCIST_API_ANONYMOUS           set to 1 to let /api/v1 POSTs run without an
                                   API key (metered as anonymous)
    DOCIST_HOST / DOCIST_PORT      dev-server bind (default 127.0.0.1:5010)
    DOCIST_MAX_UPLOAD_MB           request body cap in MiB for every tier but
                                   paid (default 50)
    DOCIST_MAX_UPLOAD_MB_PAID      request body cap in MiB for paid accounts
                                   on Merge and Convert, for PDFs and Word
                                   files (default 90; keep it at least 5 MB
                                   under a proxy's own cap; utils/uploads.py)
    DOCIST_RENDER_BUDGET           seconds from the start of a request by which
                                   Word-engine work must end (default 90)
    DOCIST_OFFICE_TIMEOUT          seconds one LibreOffice call may run
                                   (default 60)
    DOCIST_OFFICE_MEM_MB           address-space cap for LibreOffice, in MiB
                                   (default 1536)
    DOCIST_RATE_LIMIT              POSTs allowed per window per IP (default 30)
    DOCIST_RATE_WINDOW             rate-limit window in seconds (default 60)
    DOCIST_OUTPUT_MAX_AGE_MINUTES  results older than this are pruned (default
                                   1440 = 24h; pruning runs opportunistically)
    DOCIST_STAGING_TTL_MINUTES     a staged packet file expires this long after
                                   its last hold renewal (default 120)
    DOCIST_STAGING_MAX_HOURS       a staged packet file expires this long after
                                   it was staged, however often it is renewed
                                   (default 24)
    DOCIST_COOKIE_SECURE           set to 1 when serving over HTTPS
    DOCIST_COMMIT                  the deployed commit, shown (first 12
                                   characters) as "commit" in /healthz; when
                                   unset, Railway's RAILWAY_GIT_COMMIT_SHA is
                                   used, else "commit" is null
    FLASK_DEBUG                    set to 1 for the dev server's debugger

Launch settings (the same list as DEPLOYMENT.md's "Launch settings" table):

    DOCIST_CONTACT_EMAIL           the one contact address the privacy, terms
                                   and refunds pages give (unset: they show a
                                   placeholder, and startup logs a warning)
    DOCIST_LEGAL_DRAFT             /privacy, /terms and /refunds open with
                                   "Draft, not yet in effect.", carry noindex
                                   and stay out of any sitemap (default on;
                                   set to 0 to publish them)
    DOCIST_LEGAL_EFFECTIVE_DATE    the date the three pages show once
                                   DOCIST_LEGAL_DRAFT is off, printed as
                                   written (unset: a placeholder)
    DOCIST_POLAR_ACCESS_TOKEN      Polar organization access token; billing
                                   is on only when it, the product, the
                                   webhook secret and DOCIST_BASE_URL are set
                                   (utils/billing.py)
    DOCIST_POLAR_PRODUCT_ID        the one paid product, monthly
    DOCIST_POLAR_WEBHOOK_SECRET    signs Polar's deliveries to /billing/webhook
    DOCIST_POLAR_SERVER            "sandbox" (default) or "production"; any
                                   other value keeps billing off
    DOCIST_PRICE_MONTHLY           the price the pages show (default $4);
                                   display only, keep it equal to the product
    DOCIST_DATA_RETENTION_DAYS     daily usage rows, used or expired email
                                   tokens and revoked API keys are deleted
                                   this many days on (default 90; 0 turns
                                   the cleanup off; utils/retention.py)
    DOCIST_LANDING                 set to 1 to serve the landing page at /
                                   (routes/landing.py); the merge page is at
                                   /merge either way, and at / too while
                                   this is off (default off)
    DOCIST_MAKER                   the name in the landing page's "made by"
                                   clause (unset: the clause is left out)
    DOCIST_LANDING_HERO            the landing hero's picture: still-1 (the
                                   default), still-2, still-3, clip or none
                                   (the drawn figure); see routes/landing.py
    DOCIST_MCP_REMOTE              the remote connector for AI assistants
                                   and its sign-in server (default off). On
                                   only when DOCIST_BASE_URL is also a
                                   usable https origin, the OAuth issuer;
                                   otherwise every connector route is the
                                   ordinary 404 and the start log says why
                                   (mcp_remote/). Leave it off
    DOCIST_MCP_URL                 the connector's MCP endpoint, the one
                                   resource its tokens are for (default
                                   DOCIST_BASE_URL + /mcp). An https address
                                   ending in /mcp; on a host of its own, /mcp
                                   answers only there and the sign-in only on
                                   the site's host. Read once at start

Email settings (DOCIST_EMAIL_*, DOCIST_SMTP_*, DOCIST_RESEND_API_KEY) are
read by utils/mailer.py; DOCIST_BASE_URL, the public origin, only by
utils/public_url.py. DOCIST_PASSWORD and
DOCIST_PUBLIC_DEMO are gone: accounts replaced the shared-password gate, and
setting either only logs a warning.

Every gunicorn launcher passes --preload, so the secret-key resolution and
schema creation below run once in the master before the workers fork.

Operator commands:

    flask --app app set-plan EMAIL PLAN    set a user's plan ('free' or paid)
    flask --app app verify-user EMAIL      mark a user's email verified
    flask --app app cleanup-data [--dry-run]
                                           delete (or only count) the rows
                                           older than DOCIST_DATA_RETENTION_DAYS
    flask --app app delete-user EMAIL [--yes] [--skip-billing]
                                           delete an account and its data as
                                           the account page does, cancelling a
                                           live Polar subscription first
"""
import fcntl
import importlib
import os
import pkgutil
import re
import secrets
import tempfile
from datetime import timedelta

import click
from flask import Flask, jsonify, request
from werkzeug.exceptions import InternalServerError
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.pool import StaticPool
from werkzeug.middleware.proxy_fix import ProxyFix

import routes
from routes import errors
from models import User, database_url, db, utcnow
from pdf_ops import jobs, office
from pdf_ops.limits import LimitError
import mcp_remote
from mcp_remote import limits as connector_limits
from utils import billing, csrf, identity, metering, uploads
from utils.cleanup import (ConnectorJanitor, FilesJanitor, OutputJanitor,
                           PendingRevokeJanitor, RetentionJanitor, StagingJanitor)
from utils.ratelimit import RateLimiter
from utils.retention import purge_old_data


def _env_int(name, default):
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _env_days(name, default):
    """A whole number of days, 0 or more. Unset or blank gives ``default``; a
    value that is set but negative or not a whole number also gives
    ``default``, and logs a warning naming the setting."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        app.logger.warning('%s=%r is not a whole number of days (0 or more); '
                           'using %d.', name, raw, default)
        return default
    return value


def _env_flag(name, default=False):
    value = os.environ.get(name, '').strip().lower()
    if not value:
        return default
    return value in ('1', 'true', 'yes', 'on')


def _is_memory_sqlite(url):
    parsed = make_url(url)
    return (parsed.get_backend_name() == 'sqlite'
            and parsed.database in (None, '', ':memory:'))


_KEY_PATTERN = re.compile(r'[0-9a-f]{64}')


def _read_key(path):
    """The stripped key at ``path`` if it is 64 hex characters, else None.
    A missing file is None; any other read error raises."""
    try:
        with open(path) as fh:
            key = fh.read().strip()
    except FileNotFoundError:
        return None
    return key if _KEY_PATTERN.fullmatch(key) else None


def _persisted_secret_key(path):
    """Read the key at ``path``, creating it first if absent or unusable.

    No reader sees the file before its bytes are complete and on disk. A new
    key is written to a temporary file in the same directory, fsynced, and
    os.replace()d onto ``path`` under an exclusive flock on
    ``path + '.lock'``, so a reader without the lock sees no file, the whole
    old one or the whole new one. An empty or partial file
    left by older code is replaced at the next start (which signs everyone
    out; a key never fully written was never in use). Old code wrote
    token_hex(32), 64 hex characters, so its keys are kept.
    """
    key = _read_key(path)
    if key is not None:
        return key
    directory = os.path.dirname(os.path.abspath(path))
    with open(path + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            key = _read_key(path)   # another process may have just written it
            if key is not None:
                return key
            key = secrets.token_hex(32)
            fd, tmp = tempfile.mkstemp(prefix='.secret_key.', dir=directory)
            try:
                with os.fdopen(fd, 'w') as fh:
                    fh.write(key)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return key
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


app = Flask(__name__)

# Startup directories first: every path written below exists before its first
# write, on every database backend (Flask-SQLAlchemy creates instance/ only
# for a SQLite file, so it is not relied on).
os.makedirs(app.instance_path, exist_ok=True)
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['OUTPUT_FOLDER'] = 'output'
app.config['STAGING_FOLDER'] = 'staging'   # the packet builder's staged files (utils/staging.py)
app.config['FILES_FOLDER'] = 'files'       # the connector's /files store (mcp_remote/files.py)
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['OUTPUT_FOLDER'], exist_ok=True)
os.makedirs(app.config['STAGING_FOLDER'], exist_ok=True)
os.makedirs(app.config['FILES_FOLDER'], exist_ok=True)

app.config['SQLALCHEMY_DATABASE_URI'] = database_url(os.environ)
if os.environ.get('DOCIST_SECRET_KEY'):
    app.config['SECRET_KEY'] = os.environ['DOCIST_SECRET_KEY']
elif _is_memory_sqlite(app.config['SQLALCHEMY_DATABASE_URI']):
    app.config['SECRET_KEY'] = secrets.token_hex(32)  # tests: throwaway per process
else:
    app.config['SECRET_KEY'] = _persisted_secret_key(
        os.path.join(app.instance_path, 'secret_key')
    )

app.config['MAX_CONTENT_LENGTH'] = _env_int('DOCIST_MAX_UPLOAD_MB', 50) * 1024 * 1024
app.config['MAX_CONTENT_LENGTH_PAID'] = _env_int('DOCIST_MAX_UPLOAD_MB_PAID', 90) * 1024 * 1024
app.config['RENDER_BUDGET'] = _env_int('DOCIST_RENDER_BUDGET', 90)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = _env_flag('DOCIST_COOKIE_SECURE')
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['RATE_LIMIT_REQUESTS'] = _env_int('DOCIST_RATE_LIMIT', 30)
app.config['RATE_LIMIT_WINDOW'] = _env_int('DOCIST_RATE_WINDOW', 60)
app.config['RATE_LIMIT_ENABLED'] = True
app.config['OUTPUT_MAX_AGE'] = _env_int('DOCIST_OUTPUT_MAX_AGE_MINUTES', 24 * 60) * 60
app.config['STAGING_TTL_MINUTES'] = _env_int('DOCIST_STAGING_TTL_MINUTES', 120)
app.config['STAGING_MAX_HOURS'] = _env_int('DOCIST_STAGING_MAX_HOURS', 24)
app.config['CSRF_ENABLED'] = True
app.config['METERING_ENABLED'] = True
app.config['LIMIT_ANON'] = _env_int('DOCIST_LIMIT_ANON', 10)
app.config['LIMIT_FREE'] = _env_int('DOCIST_LIMIT_FREE', 50)
app.config['LIMIT_PAID'] = _env_int('DOCIST_LIMIT_PAID', 0)
app.config['API_ANONYMOUS'] = _env_flag('DOCIST_API_ANONYMOUS')
# The privacy, terms and refunds pages (routes/legal.py).
app.config['CONTACT_EMAIL'] = os.environ.get('DOCIST_CONTACT_EMAIL', '').strip()
app.config['LEGAL_DRAFT'] = _env_flag('DOCIST_LEGAL_DRAFT', default=True)
app.config['LEGAL_EFFECTIVE_DATE'] = os.environ.get('DOCIST_LEGAL_EFFECTIVE_DATE', '').strip()
# Old usage rows, spent email tokens and revoked keys (utils/retention.py).
app.config['DATA_RETENTION_DAYS'] = _env_days('DOCIST_DATA_RETENTION_DAYS', 90)
# The landing page at / (routes/landing.py), its "made by" name and its hero
# picture (routes/landing.hero_choice folds the case and falls back to still-1).
app.config['LANDING_PAGE'] = _env_flag('DOCIST_LANDING')
app.config['MAKER'] = os.environ.get('DOCIST_MAKER', '').strip()
app.config['LANDING_HERO'] = os.environ.get('DOCIST_LANDING_HERO', '')
# The remote connector's switch, off by default. mcp_remote.init_app makes it
# the effective switch: on only with a usable DOCIST_BASE_URL, read once here
# as the OAuth issuer (app.config['OAUTH_ISSUER']).
app.config['MCP_REMOTE'] = _env_flag('DOCIST_MCP_REMOTE')
app.config['MCP_URL'] = os.environ.get('DOCIST_MCP_URL', '')
mcp_remote.init_app(app)

# Polar billing (utils/billing.py): the DOCIST_POLAR_* settings and the price.
billing.init_app(app)

# Schema: create missing tables (existing ones are never altered). Then drop
# the master's connections so forked workers never share one -- except for
# in-memory SQLite, whose StaticPool holds the only connection: disposing it
# would delete the database.
db.init_app(app)
with app.app_context():
    db.create_all()
    if not isinstance(db.engine.pool, StaticPool):
        db.engine.dispose()

# Proxy trust: the client address is the N-th X-Forwarded-For entry from the
# right, so anything a client prepends is ignored. 0 = the socket peer.
RAILWAY_PROXY_HOPS = 2


def default_trusted_proxies(environ):
    """Proxy hops to trust when DOCIST_TRUSTED_PROXIES is unset.

    Railway's edge sends ``X-Forwarded-For: <client>, <internal proxy>``, and
    the internal proxy is also the socket peer, so the client is the second
    entry from the right. Trusting one hop there would count every guest as
    one of Railway's proxies. Elsewhere nothing is trusted by default.
    """
    return RAILWAY_PROXY_HOPS if environ.get('RAILWAY_ENVIRONMENT') else 0


_trusted_proxies = _env_int(
    'DOCIST_TRUSTED_PROXIES', default_trusted_proxies(os.environ)
)
if _trusted_proxies > 0:
    app.wsgi_app = ProxyFix(
        app.wsgi_app, x_for=_trusted_proxies, x_proto=_trusted_proxies
    )

identity.init_app(app)
uploads.init_app(app)
csrf.init_app(app)
metering.init_app(app)
# The Merge and Convert pages' Word hint (templates/_word_hint.html).
app.jinja_env.globals['word_engine_available'] = lambda: office.available()


def kept_for(seconds):
    """How long results are kept, in words: whole hours, or the minutes when
    that is under an hour ("24 hours", "1 hour", "30 minutes")."""
    if seconds >= 3600:
        count, unit = seconds // 3600, 'hour'
    else:
        count, unit = max(1, seconds // 60), 'minute'
    return f"{count} {unit}{'' if count == 1 else 's'}"


@app.context_processor
def _inject_limits_text():
    # The intro strip on / (templates/index.html): the anonymous daily limit
    # (the one the nav's usage line shows a visitor) and how long results stay.
    # kept_for itself serves the tool pages' where-files-go line
    # (templates/_where_files_go.html), which the Packet Builder fills with
    # its staging lifetimes.
    # merge_home is the merge page's address in the nav, the footer's
    # walkthrough link and the walkthrough itself: /merge when the landing
    # page has /, else / as it always was.
    return {'anon_limit': app.config['LIMIT_ANON'],
            'results_kept': kept_for(app.config['OUTPUT_MAX_AGE']),
            'kept_for': kept_for,
            'merge_home': '/merge' if app.config.get('LANDING_PAGE') else '/'}

if not app.config['CONTACT_EMAIL']:
    app.logger.warning(
        'DOCIST_CONTACT_EMAIL is not set: the privacy, terms and refunds '
        'pages show a placeholder where the contact address goes.'
    )
for _removed in ('DOCIST_PASSWORD', 'DOCIST_PUBLIC_DEMO'):
    if os.environ.get(_removed):
        app.logger.warning(
            '%s is set but ignored: accounts replaced the shared-password '
            'gate. Unset it.', _removed
        )
if (os.environ.get('DATABASE_URL')
        and not _is_memory_sqlite(app.config['SQLALCHEMY_DATABASE_URI'])):
    if not os.environ.get('DOCIST_SECRET_KEY'):
        app.logger.warning(
            '!!! DOCIST_SECRET_KEY is not set. The key is kept in %s, which a '
            'redeploy on an ephemeral disk loses: everyone gets signed out '
            'and anonymous usage starts over. Set DOCIST_SECRET_KEY in '
            'production.', os.path.join(app.instance_path, 'secret_key'),
        )
    if _trusted_proxies == 0:
        app.logger.warning(
            'DOCIST_TRUSTED_PROXIES is 0. Behind a reverse proxy every '
            "anonymous visitor then shares the proxy's IP and one daily "
            'allowance. Set it to the number of proxy hops (nginx: 1, Railway: 2).'
        )

# Every upload's work runs in a forked job (pdf_ops/jobs.py). Modules a job
# would otherwise import on first use are imported here, so --preload loads
# them once in the master and no job pays for them or counts them against
# its memory cap.
try:
    import ocrmypdf  # noqa: F401
    import pytesseract  # noqa: F401
except ImportError:  # pragma: no cover - optional OCR stack
    pass

# J7: one canary job at start checks that the per-job memory cap bites on
# this platform; if it doesn't, it logs an error and /healthz says so.
jobs.canary()

# Heavy work happens on POST, so that's what gets rate-limited (per client IP).
# Swappable via app.limiter so tests can install a fresh, tiny-window instance.
app.limiter = RateLimiter(
    app.config['RATE_LIMIT_REQUESTS'], app.config['RATE_LIMIT_WINDOW']
)
_janitor = OutputJanitor(max_age=app.config['OUTPUT_MAX_AGE'], interval=300)
_staging_janitor = StagingJanitor(interval=300)
# Old usage rows, spent email tokens and revoked keys: hourly is plenty for a
# limit counted in days.
_retention_janitor = RetentionJanitor(interval=3600)
# Polar subscriptions a webhook could not revoke (utils/billing.py), retried
# hourly until Polar confirms them.
_revoke_janitor = PendingRevokeJanitor(interval=3600)
# The connector's expired and idle sign-in rows (mcp_remote/oauth.sweep), on
# or off: with the switch off its tables are empty.
_connector_janitor = ConnectorJanitor(interval=600)
# The connector's /files store (mcp_remote/files.sweep): expired files, rows
# whose file a redeploy lost, and files no row names; on or off, like the
# output and staging janitors.
_files_janitor = FilesJanitor(interval=300)


def _rate_limit():
    key = identity.client_ip()
    if app.limiter.allow(key):
        return None
    retry = max(1, round(app.limiter.retry_after(key)))
    response = jsonify({
        'error': 'Too many requests — please wait a moment '
                 'and try again.'
    })
    response.status_code = 429
    response.headers['Retry-After'] = str(retry)
    return response


@app.before_request
def _before_request():
    """The one before-request chain, in order. The cheapest refusal runs first,
    and nothing that costs a DB lookup or a body parse runs before the per-IP
    limiter."""
    # 0. The remote connector's paths are the ordinary 404 while its switch is
    #    off, before anything else looks at the request.
    response = mcp_remote.gate()
    if response is not None:
        return response

    # 1. Prune stale results, sweep the packet staging store and the
    #    connector's /files store, delete database rows past the retention
    #    limit, and retry Polar revokes still pending, opportunistically
    #    (each throttled inside its janitor; all but the output and staging
    #    ones never raise).
    #    Skipped under test so suites never touch the real output, staging
    #    or files folders, or rows a test wrote.
    if not app.testing:
        _janitor.maybe_prune(app.config['OUTPUT_FOLDER'])
        _staging_janitor.maybe_sweep(app.config)
        _retention_janitor.maybe_purge(app.config, app.logger)
        _revoke_janitor.maybe_retry(app.logger)
        _connector_janitor.maybe_sweep(app.config, app.logger)
        _files_janitor.maybe_sweep(app.config, app.logger)

    # 2. Per-IP POST rate limit, so 401s and CSRF 400s are limited too. The
    #    connector's sign-in endpoints have their own limits here
    #    (mcp_remote/limits.py); the ones apps call skip the per-IP POST
    #    limit, since an assistant platform sends all its users' requests
    #    from a few shared addresses. A connector tool call's in-process
    #    /api/v1 request skips it too: its /mcp request was already limited.
    response = connector_limits.check()
    if response is not None:
        return response
    if (request.method == 'POST' and app.config['RATE_LIMIT_ENABLED']
            and not connector_limits.skips_post_limit()
            and identity.live_internal_call() is None):
        if not app.testing or app.config.get('RATE_LIMIT_FORCE'):
            response = _rate_limit()
            if response is not None:
                return response

    # 3. g.user from the session, or from the API key on /api/v1 (may 401).
    # 4. The body limit for g.user's tier, before anything reads the body
    #    (may 413 on a declared length); stamps g.request_started.
    # 5. CSRF on state-changing browser requests (may 400; may parse the form).
    # 6. The daily limit on metered operations (may 429).
    for step in (identity.load_identity, uploads.apply_limit, csrf.check_csrf,
                 metering.check):
        response = step()
        if response is not None:
            return response
    return None


@app.after_request
def _after_request(response):
    # Counts a successful metered operation and commits it.
    return metering.record(response)


@app.route('/healthz')
def healthz():
    """Unauthenticated liveness probe for reverse proxies / uptime checks.
    ``job_limits`` is false when the start-time canary found the per-job
    memory cap doesn't work on this platform (pdf_ops/jobs.py, J7)."""
    return jsonify({'status': 'ok', 'job_limits': bool(jobs.limits_enforced),
                    'commit': deployed_commit()})


def deployed_commit():
    """The first 12 characters of DOCIST_COMMIT, else of Railway's
    RAILWAY_GIT_COMMIT_SHA, else None. Read per request: it is two lookups."""
    for name in ('DOCIST_COMMIT', 'RAILWAY_GIT_COMMIT_SHA'):
        value = os.environ.get(name, '').strip()
        if value:
            return value[:12]
    return None


@app.errorhandler(LimitError)
def _limit_refused(exc):
    # Any route that doesn't answer a LimitError itself: the same JSON 400.
    return jsonify({'error': str(exc)}), 400


app.register_error_handler(404, errors.client_error)
app.register_error_handler(405, errors.client_error)


@app.errorhandler(InternalServerError)
def _server_error(exc):
    """Every 500: an exception no route caught (Flask has already logged it,
    and passes it here wrapped) or an explicit 500. The answer carries none of
    the exception's text: the fixed message as JSON under /api/v1/ and for
    every request but a page load, the HTML message page otherwise."""
    if getattr(exc, 'original_exception', None) is None:
        app.logger.error('500 on %s %s: %s', request.method, request.path, exc.description)
    if errors.wants_json():
        return errors.server_error_json()
    return errors.server_error_page()


def _user_by_email(email):
    user = db.session.execute(
        select(User).where(User.email == User.normalize_email(email))
    ).scalar_one_or_none()
    if user is None:
        raise click.ClickException(f'No user with email {email!r}.')
    return user


@app.cli.command('set-plan')
@click.argument('email')
@click.argument('plan')
def set_plan(email, plan):
    """Set EMAIL's plan to PLAN ('free', or e.g. 'monthly' / 'lifetime')."""
    user = _user_by_email(email)
    user.plan = plan.strip()[:20]
    db.session.commit()
    click.echo(f'{user.email}: plan = {user.plan}')


@app.cli.command('verify-user')
@click.argument('email')
def verify_user(email):
    """Mark EMAIL as verified (for instances without an email sender)."""
    user = _user_by_email(email)
    if user.verified_at is None:
        user.verified_at = utcnow()
        db.session.commit()
    click.echo(f'{user.email}: verified')


@app.cli.command('cleanup-data')
@click.option('--dry-run', is_flag=True,
              help='Only count the rows that would be deleted.')
def cleanup_data(dry_run):
    """Delete usage rows, used or expired email tokens and revoked API keys
    older than DOCIST_DATA_RETENTION_DAYS."""
    days = app.config['DATA_RETENTION_DAYS']
    if days <= 0:
        click.echo('DOCIST_DATA_RETENTION_DAYS is 0: cleanup is off, nothing '
                   'deleted.')
        return
    counts = purge_old_data(days, dry_run=dry_run)
    verb = 'would delete' if dry_run else 'deleted'
    click.echo(f'Older than {days} days, {verb}:')
    click.echo(f"  usage rows:     {counts['usage']}")
    click.echo(f"  email tokens:   {counts['email_tokens']}")
    click.echo(f"  revoked keys:   {counts['api_keys']}")


@app.cli.command('delete-user')
@click.argument('email')
@click.option('--skip-billing', is_flag=True,
              help="Don't call Polar: delete even if the subscription and the Polar "
                   'customer could not be removed (remove them in the Polar dashboard).')
@click.option('--yes', is_flag=True, help='Do not ask for confirmation.')
def delete_user(email, skip_billing, yes):
    """Delete EMAIL's account and its data, as the account page's delete does.

    A subscription that has not ended is revoked at Polar first and the Polar
    customer is deleted; if either fails nothing is deleted, unless
    --skip-billing is given.
    """
    from utils import account_deletion
    user = _user_by_email(email)
    if not yes:
        click.confirm(f'Delete the account {user.email} (id {user.id}) and all its data?',
                      abort=True)
    try:
        report = account_deletion.delete_account(user, skip_billing=skip_billing)
    except account_deletion.AccountGone as exc:
        raise click.ClickException(f'No user with email {email!r}.') from exc
    except account_deletion.BillingNotCancelled as exc:
        done = ('The subscription IS cancelled at Polar; ' if exc.cancelled else '')
        raise click.ClickException(
            f'Not deleted: {exc.reason} (subscription '
            f'{exc.subscription_id or "none"}). {done}No row was deleted. Retry, or '
            'remove the subscription and customer in the Polar dashboard and pass '
            '--skip-billing.') from exc
    except account_deletion.DeletionFailed as exc:
        done = ('The subscription IS cancelled at Polar and its customer deleted; '
                if exc.cancelled else '')
        raise click.ClickException(
            f'Not deleted: the database refused (see the log). {done}'
            'Every row is still there; retry.') from exc
    if report.subscription == 'revoked':
        click.echo(f'Revoked Polar subscription {report.subscription_id}.')
    elif report.subscription == 'already':
        click.echo(f'Polar subscription {report.subscription_id} was already revoked.')
    elif report.subscription == 'skipped':
        click.echo(f'WARNING: subscription {report.subscription_id or "(no Polar id)"} '
                   'was NOT cancelled (--skip-billing). Cancel it in the Polar dashboard.')
    else:
        click.echo('No live subscription.')
    if report.customer == 'deleted':
        click.echo('Deleted the Polar customer (email and name anonymised).')
    elif report.customer == 'skipped':
        click.echo(f'WARNING: Polar was not called (--skip-billing). If this account '
                   f'reached checkout, delete the customer with external id '
                   f'{report.user_id} in the Polar dashboard.')
    rows = ', '.join(f'{table} {count}' for table, count in report.rows.items())
    click.echo(f'Deleted rows: {rows}.')
    click.echo(f'Removed {report.output_files} result file(s), '
               f'{report.staged_entries} staged Packet Builder file(s) and '
               f'{report.connector_files} /files file(s).')
    sent = account_deletion.send_goodbye(report)
    click.echo(f'{report.email}: deleted; goodbye email '
               + ('sent.' if sent else 'NOT sent (see the log).'))


# Auto-register every blueprint in the routes package: any module there
# that defines a module-level `bp` is picked up — drop in a new module
# and restart the app.
for _mod_info in pkgutil.iter_modules(routes.__path__):
    _module = importlib.import_module(f'routes.{_mod_info.name}')
    _bp = getattr(_module, 'bp', None)
    if _bp is not None:
        app.register_blueprint(_bp)

if __name__ == '__main__':
    app.run(
        debug=_env_flag('FLASK_DEBUG'),
        host=os.environ.get('DOCIST_HOST', '127.0.0.1'),
        port=_env_int('DOCIST_PORT', 5010),
    )
