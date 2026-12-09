"""The launch settings are documented once, in two places that agree.

app.py's docstring has a "Launch settings" list and DEPLOYMENT.md a "Launch
settings" table. Both name the same settings in the same order, none of them
also sits in the general lists, and each is read somewhere in the code.
"""
import re
from pathlib import Path

import app as flask_app_module

ROOT = Path(__file__).resolve().parents[2]
NAME_RE = re.compile(r"DOCIST_[A-Z0-9_]+")


def _docstring_parts():
    doc = flask_app_module.__doc__
    head, marker, rest = doc.partition("\nLaunch settings")
    assert marker, "app.py's docstring has no Launch settings list"
    block = rest.split("\n\n", 2)[1]          # the indented list after the heading line
    launch = [m.group(1) for m in re.finditer(r"^    (DOCIST_[A-Z0-9_]+)", block, re.M)]
    general = [m.group(1) for m in re.finditer(r"^    (DOCIST_[A-Z0-9_]+)", head, re.M)]
    return launch, general


def _deployment_parts():
    text = (ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8")
    start = text.index("\n### Launch settings\n")
    end = text.index("\n##", start + 1)
    section = text[start:end]
    launch = re.findall(r"^\| `(DOCIST_[A-Z0-9_]+)` \|", section, re.M)
    general = re.findall(r"^\| `(DOCIST_[A-Z0-9_]+)` \|", text[:start], re.M)
    return launch, general


def test_docstring_and_deployment_list_the_same_launch_settings():
    doc_launch, _ = _docstring_parts()
    deploy_launch, _ = _deployment_parts()
    assert doc_launch, "empty Launch settings list in app.py"
    assert doc_launch == deploy_launch


def test_launch_settings_are_documented_once():
    doc_launch, doc_general = _docstring_parts()
    deploy_launch, deploy_general = _deployment_parts()
    assert not set(doc_launch) & set(doc_general)
    assert not set(deploy_launch) & set(deploy_general)


def test_every_launch_setting_is_read_by_the_code():
    sources = "\n".join(p.read_text(encoding="utf-8")
                        for p in [ROOT / "app.py", *(ROOT / "routes").glob("*.py"),
                                  *(ROOT / "utils").glob("*.py")])
    code = sources.replace(flask_app_module.__doc__, "")
    launch, _ = _docstring_parts()
    for name in launch:
        assert re.search(r"""['"]%s['"]""" % name, code), name
