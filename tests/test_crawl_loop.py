"""crawl_site end to end with HTTP stubbed: versions, changes, failures."""
import itertools

import pytest

from src import crawler, db


_site_numbers = itertools.count(1)


def _page(text):
    return '<html><body><article><h1>Title</h1><p>%s</p></article></body></html>' % text


@pytest.fixture
def site(monkeypatch):
    """A fake site. Set site.pages[url] = (status, html) and call site.crawl()."""
    class Site:
        pass

    s = Site()
    root = 'https://loop%d.example' % next(_site_numbers)
    s.root = root
    s.pages = {}

    def fake_get(url, headers=None, etag=None, last_modified=None, retries=3, timeout=15):
        status, html = s.pages.get(url, (404, ''))
        return status, {}, html

    monkeypatch.setattr(crawler, 'http_get', fake_get)
    monkeypatch.setattr(crawler, 'parse_sitemap_urls', lambda root_url: [u for u in s.pages if u != root])
    monkeypatch.setattr(crawler, 'archive_url', lambda url: {})
    monkeypatch.setattr(crawler.time, 'sleep', lambda secs: None)

    site_id = db.add_site(root, root)
    conn = db.get_conn()
    conn.execute("UPDATE Sites SET robots_txt=? WHERE id=?", ('User-agent: *\nDisallow: /private', site_id))
    conn.commit()
    conn.close()
    s.id = site_id

    def crawl():
        conn = db.get_conn()
        row = conn.execute('SELECT * FROM Sites WHERE id=?', (site_id,)).fetchone()
        conn.close()
        crawler.SiteWatcher().crawl_site(row)

    s.crawl = crawl
    return s


def _versions(site_id, url):
    conn = db.get_conn()
    rows = conn.execute('SELECT pv.* FROM PageVersions pv JOIN Pages p ON p.id=pv.page_id '
                        'WHERE pv.site_id=? AND p.url=? ORDER BY pv.id', (site_id, url)).fetchall()
    conn.close()
    return rows


def _changes(site_id):
    conn = db.get_conn()
    rows = conn.execute('SELECT c.* FROM Changes c JOIN PageVersions pv ON pv.id=c.page_version_new_id '
                        'WHERE pv.site_id=?', (site_id,)).fetchall()
    conn.close()
    return rows


def test_first_crawl_stores_one_version_per_page(site):
    a, b = site.root + '/a', site.root + '/b'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('apple pie recipe')), b: (200, _page('banana bread'))}
    site.crawl()
    assert len(_versions(site.id, a)) == 1
    assert len(_versions(site.id, b)) == 1
    assert _changes(site.id) == []


def test_changed_page_gets_a_new_version_and_a_change(site):
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('price is 4 dollars'))}
    site.crawl()
    site.pages[a] = (200, _page('price is 6 dollars'))
    site.crawl()
    versions = _versions(site.id, a)
    assert len(versions) == 2
    changes = _changes(site.id)
    assert len(changes) == 1
    assert '6 dollars' in changes[0]['added_text']
    assert '4 dollars' in changes[0]['removed_text']


def test_unchanged_page_adds_nothing(site):
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('same words every time'))}
    site.crawl()
    site.crawl()
    assert len(_versions(site.id, a)) == 1
    assert _changes(site.id) == []


def test_failed_fetch_stores_no_version(site):
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (503, '')}
    site.crawl()
    assert _versions(site.id, a) == []


def test_robots_disallowed_page_is_not_fetched(site):
    p = site.root + '/private/x'
    site.pages = {site.root: (200, '<html></html>'), p: (200, _page('secret'))}
    site.crawl()
    assert _versions(site.id, p) == []
