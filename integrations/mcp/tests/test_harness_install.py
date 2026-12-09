"""The install snippets under integrations/install/ and the shared skill.

Each agent gets its own config snippet in its own format. These tests check
that every snippet parses, that all of them start the same server the same
way, that each uses only the fields its agent documents, that the README shows
each snippet exactly as the file has it, and that the one skill meets the
naming rules of every agent that reads it. No agent CLI is needed.
"""
import json
import re
import tomllib
from pathlib import Path

import pytest

from test_tools import TOOL_NAMES

INTEGRATIONS = Path(__file__).resolve().parents[2]
INSTALL = INTEGRATIONS / 'install'
README = INTEGRATIONS / 'README.md'
SKILL = INTEGRATIONS / 'skill' / 'docist' / 'SKILL.md'

SERVER_NAME = 'docist'
COMMAND = ['uvx', '--from', '/path/to/docist/integrations/mcp', 'docist-mcp']
ENV_KEYS = {'DOCIST_API_KEY', 'DOCIST_BASE_URL'}

# Per-server fields each agent documents for a local (stdio) server.
CODEX_FIELDS = {  # RawMcpServerConfig in codex-rs/core/config.schema.json
    'command', 'args', 'env', 'env_vars', 'cwd', 'enabled', 'required',
    'startup_timeout_sec', 'startup_timeout_ms', 'tool_timeout_sec',
    'enabled_tools', 'disabled_tools', 'tools', 'default_tools_approval_mode',
}
GROK_FIELDS = {
    'command', 'args', 'env', 'enabled', 'startup_timeout_sec',
    'tool_timeout_sec', 'tool_timeouts',
}
MUSE_FIELDS = {
    'type', 'command', 'args', 'env', 'cwd', 'framing', 'enabled', 'required',
    'startup_timeout_sec', 'tool_timeout_sec', 'enabled_tools', 'disabled_tools',
}
OPENCODE_V1_FIELDS = {'type', 'command', 'environment', 'enabled', 'timeout'}
COPILOT_FIELDS = {'type', 'command', 'args', 'env', 'tools', 'timeout', 'cwd'}
PROJECT_MCP_JSON_FIELDS = {'type', 'command', 'args', 'env'}


def load(rel):
    path = INSTALL / rel
    text = path.read_text(encoding='utf-8')
    if path.suffix == '.toml':
        return tomllib.loads(text)
    return json.loads(text)


def entry(rel):
    """(server entry, its command as one list, its environment) for a snippet."""
    data = load(rel)
    if rel == 'opencode/opencode.json':
        server = data['mcp'][SERVER_NAME]
        return server, server['command'], server['environment']
    servers = data['mcp_servers'] if rel.endswith('.toml') else data['mcpServers']
    server = servers[SERVER_NAME]
    return server, [server['command'], *server['args']], server['env']


SNIPPETS = {
    'claude-code/mcp.json': PROJECT_MCP_JSON_FIELDS,
    'codex/config.toml': CODEX_FIELDS,
    'grok/config.toml': GROK_FIELDS,
    'muse-code/settings.json': MUSE_FIELDS,
    'opencode/opencode.json': OPENCODE_V1_FIELDS,
    'copilot-cli/mcp-config.json': COPILOT_FIELDS,
}


def test_every_snippet_file_is_covered():
    on_disk = {p.relative_to(INSTALL).as_posix() for p in INSTALL.rglob('*') if p.is_file()}
    assert on_disk == set(SNIPPETS)


@pytest.mark.parametrize('rel', sorted(SNIPPETS))
def test_snippet_starts_the_same_server(rel):
    server, command, env = entry(rel)
    assert command == COMMAND
    assert set(env) == ENV_KEYS
    assert set(server) <= SNIPPETS[rel], f'{rel}: fields its agent does not document'


@pytest.mark.parametrize('rel', sorted(SNIPPETS))
def test_snippet_has_only_the_docist_server(rel):
    data = load(rel)
    if rel == 'opencode/opencode.json':
        assert set(data) == {'$schema', 'mcp'} and set(data['mcp']) == {SERVER_NAME}
    elif rel.endswith('.toml'):
        assert set(data) == {'mcp_servers'} and set(data['mcp_servers']) == {SERVER_NAME}
    elif rel == 'muse-code/settings.json':
        # Muse refuses to start without schema_version 1.
        assert data['schema_version'] == 1
        assert set(data) == {'schema_version', 'mcpServers'}
    else:
        assert set(data) == {'mcpServers'} and set(data['mcpServers']) == {SERVER_NAME}


def test_project_file_takes_the_key_from_the_shell():
    # .mcp.json is meant to be committed: no key in it, only a reference that
    # Claude Code, Grok, Muse Code and Copilot CLI all expand.
    _, _, env = entry('claude-code/mcp.json')
    assert env['DOCIST_API_KEY'] == '${DOCIST_API_KEY}'


@pytest.mark.parametrize('rel', sorted(SNIPPETS))
def test_readme_shows_each_snippet_as_is(rel):
    text = (INSTALL / rel).read_text(encoding='utf-8').rstrip('\n')
    lang = 'toml' if rel.endswith('.toml') else 'json'
    assert f'```{lang}\n{text}\n```' in README.read_text(encoding='utf-8'), (
        f'README block for install/{rel} differs from the file')


def test_names_fit_every_agent():
    # Grok admits a server name that starts with a letter or underscore and
    # holds only letters, digits, "_" and "-"; Muse and Codex prefix tools as
    # mcp__<server>__<tool>, and function names are capped at 64 characters.
    assert re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', SERVER_NAME)
    assert not SERVER_NAME.endswith('_')
    for tool in TOOL_NAMES:
        assert re.fullmatch(r'[A-Za-z0-9_-]+', tool) and '__' not in tool
        assert len(f'mcp__{SERVER_NAME}__{tool}') <= 64


def skill_frontmatter():
    text = SKILL.read_text(encoding='utf-8')
    match = re.match(r'---\n(.*?)\n---\n', text, re.S)
    assert match, 'SKILL.md must start with YAML frontmatter'
    fields = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(':')
        fields[key.strip()] = value.strip()
    return fields


def test_skill_meets_every_agents_rules():
    fields = skill_frontmatter()
    # Only the two fields every agent reads; Muse warns on Claude-only fields.
    assert set(fields) == {'name', 'description'}
    name = fields['name']
    # Lowercase and hyphens, at most 64 characters, same as its folder
    # (Claude Code, Codex, Copilot CLI, Grok, OpenCode).
    assert re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', name) and len(name) <= 64
    assert name == SKILL.parent.name
    # Copilot CLI caps the description at 1024 characters.
    assert 0 < len(fields['description']) <= 1024


def test_there_is_one_skill_file():
    # Every agent that takes a skill reads this one SKILL.md unchanged, so no
    # per-agent copy should exist to drift from it.
    copies = [p for p in INTEGRATIONS.rglob('SKILL.md') if '.venv' not in p.parts]
    assert copies == [SKILL]
