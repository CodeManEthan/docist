"""The /files page's upload form can choose files.

static/style.css hides every ``input[type="file"]`` (the tool pages open
theirs from a drop area or a button's script). The /files form has neither:
its file input is the only way to choose a file, so it must not be hidden,
or Upload does nothing (the browser can't show a required, hidden input's
"select a file" message either).
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _rules(css, selector_pattern):
    """The declaration blocks of every rule whose selector list matches."""
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    return [body for selectors, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css)
            if any(re.fullmatch(selector_pattern, s.strip()) for s in selectors.split(','))]


def test_the_files_form_input_is_shown():
    with open(os.path.join(ROOT, 'static', 'style.css'), encoding='utf-8') as fh:
        css = fh.read()
    assert any('display: none' in body for body in _rules(css, r'input\[type="file"\]'))
    shown = _rules(css, r'\.files-upload input\[type="file"\]')
    assert shown and 'display: block' in shown[-1]


def test_the_template_puts_the_input_in_that_form():
    with open(os.path.join(ROOT, 'templates', 'files.html'), encoding='utf-8') as fh:
        html = fh.read()
    form = re.search(r'<form[^>]*class="files-upload"[^>]*>(.*?)</form>', html, re.S).group(1)
    assert 'type="file"' in form
