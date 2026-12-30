import html

from src import db
from src.ui import app


def _version(site_id, page_id, text, when):
    return db.insert_page_version(site_id, page_id, when, text, 'h-' + when, [])


def _site(root):
    site_id = db.add_site(root, root)
    return site_id


def test_search_result_names_the_page_and_links_the_version():
    site_id = _site('https://versions.example')
    page_id = db.upsert_page(site_id, 'https://versions.example/menu', 'https://versions.example/menu')
    vid = _version(site_id, page_id, 'VersionLinkMarker sourdough', '2026-03-01T00:00:00')
    body = app.test_client().get('/search?q=VersionLinkMarker').get_data(as_text=True)
    assert 'https://versions.example/menu' in body
    assert 'href="/version/%d"' % vid in body
    api = app.test_client().get('/api/search?q=VersionLinkMarker').get_json()['results'][0]
    assert api['url'] == 'https://versions.example/menu' and api['page_id'] == page_id


def test_version_page_shows_text_escaped_with_neighbours():
    site_id = _site('https://neighbours.example')
    page_id = db.upsert_page(site_id, 'https://neighbours.example/a', 'https://neighbours.example/a')
    v1 = _version(site_id, page_id, 'first <script>alert(1)</script>', '2026-03-01T00:00:00')
    v2 = _version(site_id, page_id, 'second', '2026-03-02T00:00:00')
    client = app.test_client()
    r = client.get('/version/%d' % v1)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert '<script>alert(1)' not in body and '&lt;script&gt;' in body
    assert 'href="/version/%d"' % v2 in body and 'Oldest version' in body
    body2 = client.get('/version/%d' % v2).get_data(as_text=True)
    assert 'href="/version/%d"' % v1 in body2 and 'Newest version' in body2
    assert client.get('/version/999999').status_code == 404


def test_version_page_does_not_link_non_http_urls():
    site_id = _site('https://js.example')
    bad = 'javascript://js.example/%0Aalert(1)'
    page_id = db.upsert_page(site_id, bad, bad)
    vid = _version(site_id, page_id, 'text', '2026-03-01T00:00:00')
    body = app.test_client().get('/version/%d' % vid).get_data(as_text=True)
    assert 'href="javascript:' not in body


def test_paging_links_keep_filters_and_empty_search_says_so():
    site_id = _site('https://paging-filters.example')
    for i in range(3):
        page_id = db.upsert_page(site_id, 'https://paging-filters.example/%d' % i, 'https://paging-filters.example/%d' % i)
        _version(site_id, page_id, 'FilterKeepMarker %d' % i, '2026-04-0%dT00:00:00' % (i + 1))
    client = app.test_client()
    body = client.get('/search?q=FilterKeepMarker&site=%d&date=2026-04&per_page=1' % site_id).get_data(as_text=True)
    next_link = html.unescape([line for line in body.splitlines() if '>Next<' in line][0])
    assert 'site=%d&' % site_id in next_link and 'date=2026-04&' in next_link and 'page=2' in next_link
    body = client.get('/search?q=NothingMatchesThisWord').get_data(as_text=True)
    assert 'No results for' in body


def test_page_history_lists_versions_newest_first():
    site_id = _site('https://history.example')
    page_id = db.upsert_page(site_id, 'https://history.example/a', 'https://history.example/a')
    v1 = _version(site_id, page_id, 'one', '2026-06-01T00:00:00')
    v2 = _version(site_id, page_id, 'two', '2026-06-02T00:00:00')
    client = app.test_client()
    body = client.get('/page/%d' % page_id).get_data(as_text=True)
    assert body.index('href="/version/%d"' % v2) < body.index('href="/version/%d"' % v1)
    assert 'href="/page/%d"' % page_id in client.get('/site/%d' % site_id).get_data(as_text=True)
    assert client.get('/page/999999').status_code == 404


def test_latest_version_lookup_uses_an_index():
    conn = db.get_conn()
    plan = ' '.join(str(tuple(r)) for r in conn.execute(
        'EXPLAIN QUERY PLAN SELECT * FROM PageVersions WHERE page_id=? ORDER BY archived_at DESC LIMIT 1', (1,)))
    conn.close()
    assert 'idx_pageversions_page' in plan


def test_search_counts_and_pages_cover_every_match():
    """The route fetched 200 rows and counted those, so 201 matches showed
    'Results (200)' and the last page was empty."""
    site_id = _site('https://many.example')
    page_id = db.upsert_page(site_id, 'https://many.example/p', 'https://many.example/p')
    for i in range(201):
        _version(site_id, page_id, 'ManyMatchMarker number %d' % i, '2026-07-01T00:00:%02d.%03d' % (i % 60, i))
    client = app.test_client()
    body = client.get('/search?q=ManyMatchMarker&per_page=100').get_data(as_text=True)
    assert 'Results (201)' in body
    assert '(201)</li>' in body.replace('\n', '')  # site facet counts all of them
    body = client.get('/search?q=ManyMatchMarker&per_page=100&page=3').get_data(as_text=True)
    assert body.count('href="/version/') == 1 and 'No results' not in body


def test_ids_too_large_for_sqlite_are_not_found():
    client = app.test_client()
    big = '9' * 25
    for path in ('/site/', '/page/', '/version/', '/search?q=x&site=', '/api/search?q=x&site='):
        assert client.get(path + big).status_code == 404, path
