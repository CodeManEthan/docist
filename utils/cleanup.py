"""Periodic pruning of OUTPUT_FOLDER, which otherwise grows forever.

Wired in as an opportunistic before-request hook: at most once every
``interval`` seconds, files older than ``max_age`` are deleted. No cron or
background thread needed for a small self-hosted deployment.
"""
import os
import time


def prune_old_files(folder, max_age, now=None):
    """Delete regular files in ``folder`` whose mtime is older than max_age seconds.

    Returns the number of files removed. Missing folders and races with
    concurrent deletes are ignored.
    """
    if now is None:
        now = time.time()
    removed = 0
    try:
        entries = os.listdir(folder)
    except OSError:
        return 0
    for name in entries:
        path = os.path.join(folder, name)
        try:
            if not os.path.isfile(path):
                continue
            if now - os.path.getmtime(path) > max_age:
                os.remove(path)
                removed += 1
        except OSError:
            continue
    return removed


def remove_owned_results(folder, owner):
    """Delete every result in ``folder`` whose stored name starts with the
    16-hex ``owner`` tag (utils/naming.py), as when its account is deleted.
    Returns the number removed."""
    from utils.naming import owner_of
    removed = 0
    try:
        entries = os.listdir(folder)
    except OSError:
        return 0
    for name in entries:
        if owner_of(name) != owner:
            continue
        try:
            os.remove(os.path.join(folder, name))
            removed += 1
        except OSError:
            continue
    return removed


class OutputJanitor:
    """Throttled wrapper: calls prune_old_files at most once per interval."""

    def __init__(self, max_age, interval):
        self.max_age = max_age
        self.interval = interval
        self._last_run = 0.0

    def maybe_prune(self, folder, now=None):
        if now is None:
            now = time.time()
        if now - self._last_run < self.interval:
            return 0
        self._last_run = now
        return prune_old_files(folder, self.max_age, now=now)


class StagingJanitor:
    """The packet staging store's sweep (utils/staging.py), at most once per
    interval, on the same opportunistic schedule as :class:`OutputJanitor`.

    A sweep removes expired and holderless entries, skipping any entry whose
    lock is held (a build or render is reading it), clears lane files
    untouched for a day, and rebuilds the ledger. ``prune_old_files`` is flat
    and mtime-only, so it isn't reused here.
    """

    def __init__(self, interval):
        self.interval = interval
        self._last_run = 0.0

    def maybe_sweep(self, config, now=None):
        if now is None:
            now = time.time()
        if now - self._last_run < self.interval:
            return 0
        self._last_run = now
        from utils.staging import Store
        return Store.from_config(config).sweep()


class RetentionJanitor:
    """Old usage rows, spent email tokens and revoked API keys
    (utils/retention.py), deleted at most once per interval on the same
    opportunistic schedule as :class:`OutputJanitor`.

    Each gunicorn worker keeps its own throttle, so several workers may run it
    close together; the deletes are safe to repeat. A failure is logged and
    swallowed: the request that happened to trigger it carries on. The time
    of the attempt is recorded before it runs, so a failing database is
    retried after one interval, not on every request.
    """

    def __init__(self, interval):
        self.interval = interval
        self._last_run = 0.0

    def maybe_purge(self, config, logger, now=None):
        if now is None:
            now = time.time()
        if now - self._last_run < self.interval:
            return None
        self._last_run = now
        from utils.retention import purge_old_data
        try:
            counts = purge_old_data(config['DATA_RETENTION_DAYS'])
        except Exception:
            logger.exception('data retention cleanup failed')
            return None
        if any(counts.values()):
            logger.info('data retention cleanup removed %s', counts)
        return counts


class PendingRevokeJanitor:
    """Polar subscriptions that still have to be revoked
    (utils/billing.retry_pending_revokes), tried again at most once per
    interval on the same opportunistic schedule as :class:`RetentionJanitor`.

    Each gunicorn worker keeps its own throttle; two retries of the same
    subscription close together are harmless, since Polar answers the second
    "already canceled". Every failed revoke is logged by the retry itself.
    Anything else that goes wrong is logged and swallowed, so the request
    that happened to trigger it carries on.
    """

    def __init__(self, interval):
        self.interval = interval
        self._last_run = 0.0

    def maybe_retry(self, logger, now=None):
        if now is None:
            now = time.time()
        if now - self._last_run < self.interval:
            return None
        self._last_run = now
        from utils.billing import retry_pending_revokes
        try:
            return retry_pending_revokes()
        except Exception:
            logger.exception('retrying pending Polar revokes failed')
            return None


class ConnectorJanitor:
    """The remote connector's sign-in rows (mcp_remote/oauth.sweep): expired
    codes and tokens, grants unused for 30 days, unapproved registrations
    past 24 hours and approved clients long without a grant. Runs at most
    once per interval on the same opportunistic schedule as
    :class:`RetentionJanitor`, and like it is safe to repeat across workers.
    A failure is logged and swallowed. Returns the rows deleted, or None
    when it did not run or failed."""

    def __init__(self, interval):
        self.interval = interval
        self._last_run = 0.0

    def maybe_sweep(self, config, logger, now=None):
        if now is None:
            now = time.time()
        if now - self._last_run < self.interval:
            return None
        self._last_run = now
        from mcp_remote import oauth
        try:
            counts = oauth.sweep(config['DATA_RETENTION_DAYS'])
        except Exception:
            logger.exception('connector sign-in cleanup failed')
            return None
        total = sum(counts.values())
        if total:
            logger.info('connector sign-in cleanup removed %s', counts)
        return total


class FilesJanitor:
    """The remote connector's /files store (mcp_remote/files.sweep): expired
    files and their rows, rows whose file is lost, and files no row names
    that are over 15 minutes old. Runs at most once per interval on the same
    opportunistic schedule as :class:`OutputJanitor`, and is safe to repeat
    across workers. A failure is logged and swallowed. Returns the counts, or
    None when it did not run or failed."""

    def __init__(self, interval):
        self.interval = interval
        self._last_run = 0.0

    def maybe_sweep(self, config, logger, now=None):
        if now is None:
            now = time.time()
        if now - self._last_run < self.interval:
            return None
        self._last_run = now
        from mcp_remote import files
        try:
            counts = files.sweep(config)
        except Exception:
            logger.exception('connector file cleanup failed')
            return None
        if any(counts.values()):
            logger.info('connector file cleanup removed %s', counts)
        return counts
