"""The start log line CONNECTOR.md tells the operator to look for.

"Turning it on" says the start log reads ``Remote connector on, issuer …,
MCP endpoint ….``. Neither the dev server nor gunicorn shows a log record
below WARNING from the app's logger, so the line has to be logged at a level
that is shown.
"""
import logging

from flask import Flask

import mcp_remote


def test_the_on_line_is_logged_where_the_start_log_shows_it(monkeypatch, caplog):
    monkeypatch.setenv('DOCIST_BASE_URL', 'https://docist.example')
    probe = Flask('probe')
    probe.config['MCP_REMOTE'] = True
    probe.config['MCP_URL'] = None
    caplog.set_level(logging.DEBUG)
    mcp_remote.init_app(probe)
    lines = [r for r in caplog.records if r.getMessage().startswith('Remote connector on')]
    assert lines, caplog.text
    assert lines[0].levelno >= logging.WARNING
    assert probe.logger.getEffectiveLevel() > logging.INFO   # why INFO wouldn't show
