"""The changes pages and the Atom feed."""
import xml.etree.ElementTree as ET

import pytest

from src import db, ui
from src.ui import app

ATOM = '{http://www.w3.org/2005/Atom}'


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'c.db')
    db.init_db()
    return app.test_client()


def _change(root, old, new, images=()):
    site_id = db.add_site(root, root)
    page_id = db.upsert_page(site_id, root + '/a', root + '/a')
    v1 = db.insert_page_version(site_id, page_id, '2026-01-01T00:00:00', old, 'h1', [])
    v2 = db.insert_page_version(site_id, page_id, '2026-01-02T00:00:00', new, 'h2', [])
    db.insert_change(v1, v2, new, old, list(images))
    return site_id, v1, v2


def test_changes_are_listed_escaped_with_links(client):
    assert 'No changes yet' in client.get('/changes').get_data(as_text=True)
    site_id, v1, v2 = _change('https://c1.example', 'Bread $4', 'Bread <script>$6', ['https://c1.example/new.png'])
    _change('https://c2.example', 'other old', 'other new')
    body = client.get('/site/%d/changes' % site_id).get_data(as_text=True)
    assert '- Bread $4' in body and '+ Bread &lt;script&gt;$6' in body and '<script>' not in body
    assert 'href="/version/%d"' % v1 in body and 'href="/version/%d"' % v2 in body
    assert 'https://c1.example/a' in body and 'new.png' in body and 'other new' not in body
    assert 'other new' in client.get('/changes').get_data(as_text=True)
    assert '/site/%d/changes' % site_id in client.get('/site/%d' % site_id).get_data(as_text=True)
    assert client.get('/site/99/changes').status_code == 404


def test_changes_are_paged(client):
    for i in range(21):
        _change('https://c1.example', 'old', 'new number %d.' % i)
    first, second = (client.get('/changes?page=%s' % n).get_data(as_text=True) for n in ('1', '2'))
    assert 'number 20.' in first and 'number 0.' not in first and 'Older' in first
    assert 'number 0.' in second and 'Older' not in second and 'Newer' in second
    assert client.get('/changes?page=x').status_code == 200


def test_feed_is_valid_atom_even_with_control_characters(client):
    site_id, _, v2 = _change('https://c1.example', 'a & b', 'c \x08< d', ['https://c1.example/new.png'])
    _change('https://c2.example', 'x', 'y')
    r = client.get('/feed.atom?site=%d' % site_id)
    assert r.content_type.startswith('application/atom+xml')
    feed = ET.fromstring(r.data)
    entry, = feed.findall(ATOM + 'entry')
    assert entry.find(ATOM + 'content').text == '- a & b\n+ c < d\n+ image https://c1.example/new.png'
    assert entry.find(ATOM + 'link').get('href').endswith('/version/%d' % v2)
    assert feed.find(ATOM + 'updated').text.endswith('Z')
    assert len(ET.fromstring(client.get('/feed.atom').data).findall(ATOM + 'entry')) == 2
    ids = [[e.text for e in ET.fromstring(client.get('/feed.atom', headers={'Host': h}).data).iter(ATOM + 'id')] for h in ('localhost', '10.0.0.5:80')]
    assert ids[0] == ids[1] and len(set(ids[0])) == 3
    assert client.get('/feed.atom?site=99').status_code == 404
    assert client.get('/feed.atom?site=x').status_code == 404


def test_feed_links_are_https_behind_a_proxy_that_is(client):
    _change('https://c1.example', 'x', 'y')
    for proto, scheme in (('https', 'https'), ('https, http', 'https'), ('http', 'http')):
        feed = ET.fromstring(client.get('/feed.atom', headers={'X-Forwarded-Proto': proto}).data)
        assert [e.get('href').partition(':')[0] for e in feed.iter(ATOM + 'link')] == [scheme] * 2


def test_a_very_long_change_is_cut_and_says_so(client, monkeypatch):
    _change('https://c1.example', 'old\n' * 10, 'new\n' * 3)
    monkeypatch.setattr(ui, 'CHANGE_CHARS', 20)
    for path in ('/changes', '/feed.atom'):
        text = client.get(path).get_data(as_text=True)
        assert text.count('- old') == 5 and text.count('+ new') == 3 and text.count('cut here') == 1
