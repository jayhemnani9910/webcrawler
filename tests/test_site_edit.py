"""The site edit form."""
from src import db
from src.ui import app


def _site(root):
    return db.add_site(root, root)


def _row(site_id):
    conn = db.get_conn()
    row = conn.execute('SELECT * FROM Sites WHERE id=?', (site_id,)).fetchone()
    conn.close()
    return row


def test_ignore_patterns_are_saved_and_shown():
    site_id = _site('https://ignore-form.example')
    client = app.test_client()
    form = {'active': 'on', 'crawl_delay': '2', 'ignore_patterns': 'Updated: .*\r\n<b>\\d+</b>'}
    assert client.post('/site/%d/edit' % site_id, data=form).status_code == 302
    assert _row(site_id)['ignore_patterns'].splitlines() == ['Updated: .*', '<b>\\d+</b>']
    body = client.get('/site/%d/edit' % site_id).get_data(as_text=True)
    assert 'Updated: .*' in body and '&lt;b&gt;\\d+' in body
    # A post without the field keeps them, an empty field clears them.
    client.post('/site/%d/edit' % site_id, data={'active': 'on', 'crawl_delay': '3'})
    assert _row(site_id)['ignore_patterns'] and _row(site_id)['crawl_delay'] == 3
    client.post('/site/%d/edit' % site_id, data={'active': 'on', 'ignore_patterns': ' '})
    assert _row(site_id)['ignore_patterns'] is None


def test_a_broken_ignore_pattern_is_refused():
    site_id = _site('https://ignore-bad.example')
    r = app.test_client().post('/site/%d/edit' % site_id, data={'ignore_patterns': 'fine\n(<script>'})
    assert r.status_code == 400
    assert '<script>' not in r.get_data(as_text=True)
    row = _row(site_id)
    assert row['ignore_patterns'] is None and row['active'] == 1


def test_css_selector_is_checked_and_saved():
    site_id = _site('https://selector-form.example')
    client = app.test_client()
    assert client.post('/site/%d/edit' % site_id, data={'css_selector': ' #price '}).status_code == 302
    assert _row(site_id)['css_selector'] == '#price'
    assert client.post('/site/%d/edit' % site_id, data={'css_selector': 'div['}).status_code == 400
    assert _row(site_id)['css_selector'] == '#price'


def test_text_mode_and_browser_are_kept_unless_sent():
    site_id = _site('https://modes-form.example')
    client = app.test_client()
    page_id = db.upsert_page(site_id, 'https://modes-form.example/', 'https://modes-form.example/')
    db.mark_page_archived(page_id, '2026-01-01T00:00:00', ('"v1"', None))

    def etag():
        conn = db.get_conn()
        value = conn.execute('SELECT etag FROM Pages WHERE id=?', (page_id,)).fetchone()[0]
        conn.close()
        return value

    client.post('/site/%d/edit' % site_id, data={'active': 'on'})
    assert (_row(site_id)['whole_page'], _row(site_id)['use_browser'], etag()) == (1, 0, '"v1"')
    client.post('/site/%d/edit' % site_id, data={'active': 'on', 'whole_page': '0', 'use_browser': '1'})
    assert (_row(site_id)['whole_page'], _row(site_id)['use_browser'], etag()) == (0, 1, None)
    db.mark_page_archived(page_id, '2026-01-01T00:00:00', ('"v1"', None))
    client.post('/site/%d/edit' % site_id, data={'active': 'on', 'ignore_patterns': 'Price.*'})
    assert etag() is None  # a change the old patterns hid would stay hidden


def test_odd_headers_and_patterns_are_answered_not_crashed_on(monkeypatch):
    site_id = _site('https://odd-form.example')
    client = app.test_client()
    url = '/site/%d/edit' % site_id
    assert client.post(url, data={'active': 'on'}, headers={'Origin': 'http://[x'}).status_code == 403
    assert client.post(url, data={'active': 'on'}, headers={'Origin': 'http://localhost'}).status_code == 302
    for pattern in ('a{99999999999999999999}', '(' * 5000 + ')' * 5000):
        assert client.post(url, data={'active': 'on', 'ignore_patterns': pattern}).status_code == 400
    monkeypatch.setenv('WPS_ADMIN_TOKEN', 'token')
    assert client.get('/admin/metrics', headers={'X-Admin-Token': 'é'}).status_code == 401
