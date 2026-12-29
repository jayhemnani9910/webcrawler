import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from src import db
from src.ui import app


def test_api_search_no_query():
    client = app.test_client()
    r = client.get('/api/search')
    assert r.status_code == 200
    data = r.get_json()
    assert 'results' in data and isinstance(data['results'], list)


def test_api_search_query_returns_list():
    site_id = db.add_site('https://example.com', 'example.com')
    page_id = db.upsert_page(site_id, 'https://example.com', 'example.com')
    vid = db.insert_page_version(site_id, page_id, '2026-01-01T00:00:00', 'AnthropicApiSearchMarker makes Claude', 'deadbeef', [])

    client = app.test_client()
    r = client.get('/api/search?q=AnthropicApiSearchMarker')
    assert r.status_code == 200
    data = r.get_json()
    results = data.get('results', [])
    assert isinstance(results, list) and len(results) == 1
    row = results[0]
    assert row['page_version_id'] == vid
    assert row['content_hash'] == 'deadbeef'
    assert row['site_id'] == site_id
    assert row['archived_at'] == '2026-01-01T00:00:00'
    assert 'AnthropicApiSearchMarker' in row['snippet']

def test_search_paging_params_are_bounded():
    """per_page=0 made `page*per_page < total` always true, so Next never ended,
    and a negative page sliced rows from the wrong end."""
    site_id = db.add_site('https://paging.example', 'https://paging.example')
    page_id = db.upsert_page(site_id, 'https://paging.example/', 'https://paging.example/')
    db.insert_page_version(site_id, page_id, '2026-01-01T00:00:00', 'PagingBoundMarker text', 'p1', [])
    client = app.test_client()
    body = client.get('/search?q=PagingBoundMarker&per_page=0').get_data(as_text=True)
    assert 'Next' not in body and 'PagingBoundMarker' in body
    body = client.get('/search?q=PagingBoundMarker&page=-3').get_data(as_text=True)
    assert 'Page 1 ' in body and 'PagingBoundMarker' in body


def test_index_shows_site_status():
    site_id = db.add_site('https://status.example', 'https://status.example')
    conn = db.get_conn()
    conn.execute("UPDATE Sites SET status='error' WHERE id=?", (site_id,))
    conn.commit()
    conn.close()
    body = app.test_client().get('/').get_data(as_text=True)
    assert 'https://status.example' in body and 'status: error' in body


def test_site_edit_rejects_a_user_agent_that_breaks_requests():
    site_id = db.add_site('https://ua.example', 'https://ua.example')
    client = app.test_client()
    for bad in ('bot\r\nX-Evil: 1', 'bot ☃'):
        r = client.post('/site/%d/edit' % site_id, data={'active': 'on', 'user_agent': bad, 'crawl_delay': '1'})
        assert r.status_code == 400
    r = client.post('/site/%d/edit' % site_id, data={'active': 'on', 'user_agent': '  MyBot/1.0 (+https://x.test) ', 'crawl_delay': '1'})
    assert r.status_code == 302
    conn = db.get_conn()
    assert conn.execute('SELECT user_agent FROM Sites WHERE id=?', (site_id,)).fetchone()[0] == 'MyBot/1.0 (+https://x.test)'
    conn.close()


def test_site_edit_refuses_a_post_from_another_origin():
    site_id = db.add_site('https://csrf.example', 'https://csrf.example')
    client = app.test_client()
    form = {'active': 'on', 'user_agent': 'evil', 'crawl_delay': '9'}
    r = client.post('/site/%d/edit' % site_id, data=form, headers={'Origin': 'http://evil.test'})
    assert r.status_code == 403
    conn = db.get_conn()
    row = conn.execute('SELECT user_agent FROM Sites WHERE id=?', (site_id,)).fetchone()
    conn.close()
    assert row['user_agent'] is None
    r = client.post('/site/%d/edit' % site_id, data=form, headers={'Origin': 'http://localhost'})
    assert r.status_code == 302
    r = client.post('/site/%d/edit' % site_id, data=form)
    assert r.status_code == 302


def test_search_survives_huge_page_and_blank_query():
    client = app.test_client()
    assert client.get('/search?q=anything&page=99999999999999999999').status_code == 200
    body = client.get('/search?q=%20%20').get_data(as_text=True)
    assert 'Results (' not in body and 'No results' not in body
    assert client.get('/api/search?q=%20').get_json() == {'results': []}


def test_api_search_filters_pages_and_counts():
    ids = []
    for name in ('api-one', 'api-two'):
        root = 'https://%s.example' % name
        ids.append(db.add_site(root, root))
        for i in range(3):
            page_id = db.upsert_page(ids[-1], '%s/%d' % (root, i), '%s/%d' % (root, i))
            db.insert_page_version(ids[-1], page_id, '2026-0%d-01T00:00:00' % (i + 1), 'ApiPagingMarker', 'h', [])
    client = app.test_client()
    everything = client.get('/api/search?q=ApiPagingMarker').get_json()
    assert everything['total'] == 6 and len(everything['results']) == 6
    part = client.get('/api/search?q=ApiPagingMarker&site=%d&limit=2&offset=2' % ids[1]).get_json()
    assert part['total'] == 3 and [r['site_id'] for r in part['results']] == [ids[1]]
    assert client.get('/api/search?q=ApiPagingMarker&date=2026-02').get_json()['total'] == 2
    assert client.get('/api/search?q=ApiPagingMarker&site=x').status_code == 400
