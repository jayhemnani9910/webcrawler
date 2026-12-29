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
