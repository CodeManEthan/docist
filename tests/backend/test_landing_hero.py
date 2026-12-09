"""The landing hero's picture, chosen by DOCIST_LANDING_HERO.

app.py reads the setting into app.config['LANDING_HERO']; the tests set the
config. Each option draws its own element, an unknown value falls back to
the default, the preview page exists only in debug and testing mode, and
every file the template can point at is in static/.
"""
import os
import re

import pytest

import app as flask_app_module
from routes import landing

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERO_RE = re.compile(r'<section class="landing-hero">(.*?)</section>', re.S)


@pytest.fixture
def landing_on(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_PAGE', True)
    return client


def _hero_body(client, monkeypatch, value):
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_HERO', value)
    response = client.get('/')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    return body, HERO_RE.search(body).group(1)


def _attrs(tag):
    return dict(re.findall(r'([\w:-]+)(?:="([^"]*)")?', tag))


@pytest.mark.parametrize('choice', ['still-1', 'still-2', 'still-3'])
def test_each_still_renders_its_picture(landing_on, monkeypatch, choice):
    body, hero = _hero_body(landing_on, monkeypatch, choice)
    assert f'data-hero="{choice}"' in hero
    assert f'<source type="image/webp" srcset="/static/hero/hero-{choice}.webp">' in hero
    img = re.search(r'<img [^>]*>', hero).group(0)
    attrs = _attrs(img)
    assert attrs['src'] == f'/static/hero/hero-{choice}.png'
    assert (attrs['width'], attrs['height']) == ('1280', '960')
    assert attrs['alt'] == landing.HERO_STILLS[choice] and len(attrs['alt']) > 40
    assert attrs['loading'] == 'eager' and attrs['fetchpriority'] == 'high'
    assert '<video' not in hero and 'landing-visual' not in hero
    # Link previews use the still's PNG, as an absolute URL on this host.
    assert f'<meta property="og:image" content="http://localhost/static/hero/hero-{choice}.png">' in body
    assert f'<meta name="twitter:image" content="http://localhost/static/hero/hero-{choice}.png">' in body
    assert '<meta name="twitter:card" content="summary_large_image">' in body


def test_clip_renders_a_looping_muted_video_with_poster(landing_on, monkeypatch):
    body, hero = _hero_body(landing_on, monkeypatch, 'clip')
    video = re.search(r'<video [^>]*>', hero).group(0)
    attrs = _attrs(video)
    for name in ('autoplay', 'muted', 'loop', 'playsinline'):
        assert name in attrs, name
    assert attrs['poster'] == '/static/hero/hero-clip-poster.jpg'
    assert (attrs['width'], attrs['height']) == ('1024', '768')
    assert '<source src="/static/hero/hero-clip.webm" type="video/webm">' in hero
    assert '<source src="/static/hero/hero-clip.mp4" type="video/mp4">' in hero
    # The text alternative, tied to the video.
    caption_id = attrs['aria-describedby']
    assert f'id="{caption_id}">{landing.HERO_CLIP_TEXT}</figcaption>' in hero
    # The script that keeps it still for reduced motion.
    assert '<script src="/static/landing-hero.js"></script>' in hero
    assert '<img' not in hero
    assert '<meta property="og:image" content="http://localhost/static/hero/hero-clip-poster.jpg">' in body
    assert '<meta name="twitter:image" content="http://localhost/static/hero/hero-clip-poster.jpg">' in body


def test_none_keeps_the_drawn_figure_and_no_image_meta(landing_on, monkeypatch):
    body, hero = _hero_body(landing_on, monkeypatch, 'none')
    assert '<figure class="landing-visual" aria-label="Four files become one PDF packet">' in hero
    assert 'landing-shot' not in hero and '<img' not in hero and '<video' not in hero
    assert 'og:image' not in body and 'twitter:image' not in body
    assert '<meta name="twitter:card" content="summary">' in body


@pytest.mark.parametrize('value', ['', 'still-9', 'gif', '  ', 'STILL-1 '])
def test_unknown_or_unset_value_falls_back_to_the_default(landing_on, monkeypatch, value):
    _, hero = _hero_body(landing_on, monkeypatch, value)
    assert landing.HERO_DEFAULT == 'still-1'
    assert 'data-hero="still-1"' in hero


def test_value_is_trimmed_and_case_folded():
    assert landing.hero_choice(' Clip ') == 'clip'
    assert landing.hero_choice('None') == 'none'


def test_every_hero_file_exists_in_static():
    files = landing.hero_files()
    # Three stills in two formats, the clip in two, and its poster.
    assert len(files) == 9
    for path in files:
        assert path.startswith('/static/hero/'), path
        disk = os.path.join(ROOT, path.lstrip('/'))
        assert os.path.isfile(disk) and os.path.getsize(disk) > 0, path


def test_every_media_path_in_the_rendered_hero_exists(landing_on, monkeypatch):
    for choice in landing.HERO_OPTIONS:
        body, _ = _hero_body(landing_on, monkeypatch, choice)
        for path in set(re.findall(r'/static/hero/[\w.-]+', body)):
            assert os.path.isfile(os.path.join(ROOT, path.lstrip('/'))), (choice, path)
            assert landing_on.get(path).status_code == 200, path


def test_switch_off_root_is_the_merge_page_without_hero(client, monkeypatch):
    monkeypatch.setitem(flask_app_module.app.config, 'LANDING_HERO', 'clip')
    body = client.get('/').get_data(as_text=True)
    assert '<title>Docist &mdash; Merge &amp; Convert</title>' in body
    assert 'landing' not in body.split('</head>')[0]
    for marker in ('/static/hero/', 'landing-shot', 'og:image', 'landing-hero.js'):
        assert marker not in body, marker


# ---- The preview page ----

def test_preview_lists_the_four_options_in_testing_mode(client):
    response = client.get('/landing/hero-preview')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    labels = re.findall(r'<p class="hero-preview-label">(\S+) <small>([\w-]+)</small></p>', body)
    assert labels == [('1', 'still-1'), ('2', 'still-2'), ('3', 'still-3'), ('clip', 'clip')]
    assert body.count('<section class="landing-hero">') == 4
    assert 'data-hero="still-1"' in body and 'data-hero="clip"' in body
    # Only the first picture is fetched eagerly, and ids stay unique.
    assert body.count('fetchpriority="high"') == 1
    ids = re.findall(r' id="([^"]+)"', body)
    assert len(ids) == len(set(ids))
    assert '<meta name="robots" content="noindex">' in body


@pytest.mark.parametrize('debug', [False, True])
def test_preview_is_404_outside_debug_and_testing(client, monkeypatch, debug):
    app = flask_app_module.app
    monkeypatch.setitem(app.config, 'TESTING', False)
    monkeypatch.setattr(app, 'debug', debug)
    response = client.get('/landing/hero-preview')
    assert response.status_code == (200 if debug else 404)
