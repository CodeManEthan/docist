"""The connector's setup page, /connect: how to add Docist to an AI assistant.

    GET /connect     the connector's address, the steps for each assistant,
                     the tools it offers, how files reach it, and where the
                     privacy page, terms and contact address are

Every path here is the ordinary 404 while the connector's switch is off
(``mcp_remote.gate``, the first step of the request chain), so the live site
never points anyone at an endpoint that isn't there. The footer's link to
the page shows under the same condition (``connect_link``, below).

Each assistant is added in one of two ways: from the directory or
marketplace where Docist is listed, or, where there is none or before the
listing is live, with the assistant's own command or menu for a remote MCP
server at the connector's address, followed by its OAuth sign-in to a Docist
account. No step clones Docist's repository, installs a package or carries a
key. Each row says how and when its steps were checked; an assistant whose
steps no one could check says so and gives only the address.

The address shown is the one every connector token is bound to
(``mcp_remote.resource_url()``, from ``DOCIST_MCP_URL``), and the tools are
the ones ``tools/list`` gives (``mcp_remote.tools.definitions()``), so the
page can't drift from the endpoint. The rows are in :data:`HARNESSES`;
CONNECTOR.md says when to change them (a listing going live, a re-check).
"""
from dataclasses import dataclass

from flask import Blueprint, current_app, render_template

import mcp_remote
from mcp_remote import files as connector_files
from mcp_remote import tools as connector_tools
from models import OAUTH_TTL
from routes.legal import PLACEHOLDER, legal_pages_published

bp = Blueprint('connect', __name__)

PAGE_HEADERS = {
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "frame-ancestors 'none'",
}

# How a row's steps were checked.
TESTED = 'tested'          # run against a running Docist connector
DOCS = 'docs'              # read in the assistant's own documentation
UNVERIFIED = 'unverified'  # neither: the page gives only the address

# Where an assistant is used: a chat app, or a coding agent in a terminal.
APP = 'app'
AGENT = 'agent'


@dataclass(frozen=True)
class Step:
    """One step: words, and a command to type when there is one. ``{url}``
    in either is the connector's address."""
    text: str
    command: str = ''


@dataclass(frozen=True)
class Harness:
    key: str
    name: str
    kind: str                 # APP or AGENT
    steps: tuple              # Steps that add Docist by its address
    check: str                # TESTED, DOCS or UNVERIFIED
    checked_on: str           # the date of that check, YYYY-MM-DD
    how: str                  # how it was checked, in a sentence
    source: str               # the documentation read for them ('' for none)
    directory: str = ''       # where Docist is listed, when it is
    listed: bool = False      # the listing is live: show the directory first


HARNESSES = (
    Harness(
        key='claude', name='Claude (claude.ai, Claude Desktop, Cowork)', kind=APP,
        directory="Claude's Connectors Directory",
        steps=(
            Step('Open Customize, then Connectors. Click "+ Add", then "Add custom '
                 'connector". On Team and Enterprise an owner does this once for '
                 'everyone instead: Organization settings, then Connectors, click Add, '
                 'then Custom, then Web.'),
            Step('Enter the address below, continue, keep OAuth as the sign-in method, '
                 'and click Add.', '{url}'),
            Step('Turn it on. On Free, Pro and Max: in a chat, click +, then '
                 'Connectors, and switch Docist on. On Team and Enterprise, each '
                 'member: open Customize, then Connectors, and click Connect on Docist. '
                 'When a Docist window opens, sign in and click Allow.'),
        ),
        check=DOCS, checked_on='2026-12-09',
        how=("Followed Claude's help article, for an account of your own and for a "
             "Team or Enterprise organization. A custom connector works on every plan; "
             "the free plan allows one."),
        source='https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp'),
    Harness(
        key='chatgpt', name='ChatGPT', kind=APP,
        directory="OpenAI's app directory",
        steps=(
            Step('Open Plugins, select +, then "Add custom MCP server".'),
            Step('Name it Docist and enter the address below under Connection.', '{url}'),
            Step('Choose OAuth, accept the warning, select "Create as a plugin" and '
                 'install it. Sign in to Docist when asked and click Allow.'),
        ),
        check=DOCS, checked_on='2026-12-09',
        how=("Followed OpenAI's help article. Custom servers are for ChatGPT Business "
             "and Enterprise/Edu workspaces on the web, added by an admin or owner."),
        source='https://help.openai.com/en/articles/12584461-developer-mode-and-mcp-apps-in-chatgpt'),
    Harness(
        key='claude-code', name='Claude Code', kind=AGENT,
        directory="Claude's Connectors Directory",
        steps=(
            Step('Add Docist:', 'claude mcp add --transport http --scope user docist {url}'),
            Step('Sign in: run /mcp in Claude Code, pick docist, and sign in to Docist '
                 'in the browser (or run the command below).', 'claude mcp login docist'),
        ),
        check=TESTED, checked_on='2026-12-09',
        how=("Ran Claude Code 2.1.340 against a running Docist connector: the command "
             "added it and Claude Code reported that it needs sign-in. The sign-in step "
             "follows Claude Code's documentation."),
        source='https://code.claude.com/docs/en/mcp'),
    Harness(
        key='codex', name='OpenAI Codex CLI', kind=AGENT,
        directory="OpenAI's app directory",
        steps=(
            Step('Add Docist. Codex finds the sign-in and opens Docist in your '
                 'browser: sign in and click Allow.', 'codex mcp add docist --url {url}'),
            Step('If the sign-in was closed before it finished, run:',
                 'codex mcp login docist'),
        ),
        check=TESTED, checked_on='2026-12-09',
        how=("Ran Codex CLI 0.153.0 against a running Docist connector, with the steps "
             "from its own help: the command added it, registered with Docist's sign-in "
             "and started it."),
        source=''),
    Harness(
        key='grok', name='Grok Build', kind=AGENT,
        directory='the Grok Build Marketplace',
        steps=(
            Step('Add Docist:', 'grok mcp add --transport http docist {url}'),
            Step('Sign in: run /mcps in Grok, select docist and press i, then sign in to '
                 'Docist in the browser.'),
        ),
        check=TESTED, checked_on='2026-12-09',
        how=("Ran Grok Build 1.0.92 against a running Docist connector: the command added "
             "it and grok mcp doctor reported that it needs sign-in. The sign-in step "
             "follows Grok Build's user guide."),
        source='https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/07-mcp-servers.md'),
    Harness(
        key='muse', name='Muse Code', kind=AGENT,
        steps=(
            Step('Add Docist:', 'muse mcp add docist --url {url} --user'),
            Step('Sign in to Docist in the browser:', 'muse mcp login docist'),
        ),
        check=TESTED, checked_on='2026-12-09',
        how=("Ran Muse Code 1.4.28 against a running Docist connector, with the steps "
             "from its own help: the command added it and muse mcp list showed it "
             "signed out, waiting for muse mcp login."),
        source=''),
    Harness(
        key='opencode', name='OpenCode', kind=AGENT,
        steps=(
            Step('Add Docist:', 'opencode mcp add docist --url {url}'),
            Step('Sign in to Docist in the browser:', 'opencode mcp auth docist'),
        ),
        check=TESTED, checked_on='2026-12-09',
        how=("Ran OpenCode 1.19.5 against a running Docist connector, with the steps "
             "from its own help: the command added it and opencode mcp list reported "
             "that it needs authentication."),
        source=''),
    Harness(
        key='antigravity', name='Google Antigravity', kind=AGENT,
        directory="Antigravity's MCP Store",
        steps=(
            Step('Add Docist:', 'agy mcp add --type http docist {url}'),
            Step('Sign in: run /mcp, select docist (marked Auth Needed) and choose '
                 'Authenticate. In the Antigravity app, click Authenticate under the server '
                 'in Customizations instead.'),
        ),
        check=DOCS, checked_on='2026-12-09',
        how=("Followed Antigravity's MCP documentation, which says it signs in to servers "
             "like Docist's itself. Not run here."),
        source='https://antigravity.google/docs/mcp'),
    Harness(
        key='copilot', name='GitHub Copilot CLI', kind=AGENT,
        directory='awesome-copilot',
        steps=(
            Step("Add Docist's address as a remote (HTTP) MCP server.", '{url}'),
        ),
        check=UNVERIFIED, checked_on='2026-12-09',
        how=("Unverified. Copilot CLI's documentation shows how to add a remote server but "
             "not whether it signs in to one with OAuth, and it was not run here."),
        source='https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers'),
)


def _fill(text, url):
    return text.replace('{url}', url)


def harness_rows(url):
    """The rows the page shows, with ``url`` put into each step."""
    rows = []
    for harness in HARNESSES:
        steps = [Step(_fill(step.text, url), _fill(step.command, url))
                 for step in harness.steps]
        rows.append({'harness': harness, 'steps': steps})
    return rows


@bp.app_context_processor
def _connect_link():
    # The footer's link to /connect, only while the page answers.
    return {'connect_link': mcp_remote.enabled()}


@bp.after_request
def _headers(response):
    # While the switch is off the gate's 404 is left exactly the ordinary one.
    if mcp_remote.enabled():
        response.headers.update(PAGE_HEADERS)
    return response


@bp.route('/connect')
def page():
    config = current_app.config
    url = mcp_remote.resource_url()
    tools = [{'name': tool['name'], 'title': tool['title']}
             for tool in connector_tools.definitions()]
    return render_template(
        'connect.html',
        connector_url=url,
        harnesses=harness_rows(url),
        tools=tools,
        files_kept_seconds=connector_files.max_age_seconds(config),
        idle_days=OAUTH_TTL['refresh'].days,
        legal_published=legal_pages_published(),
        contact_email=(config.get('CONTACT_EMAIL') or '').strip(),
        contact_placeholder=PLACEHOLDER,
        TESTED=TESTED, DOCS=DOCS, UNVERIFIED=UNVERIFIED, APP=APP, AGENT=AGENT,
    )
