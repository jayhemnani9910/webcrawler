"""crawl_site end to end with HTTP stubbed: versions, changes, failures."""
import itertools

import pytest

from src import crawler, db, envelope
from src.ui import app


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

    s.validators = {}  # url -> (etag, last_modified) the fake server sends
    s.requests = []    # (url, etag, last_modified) the crawler sent

    def fake_get(url, headers=None, etag=None, last_modified=None, retries=3, timeout=15):
        s.requests.append((url, etag, last_modified))
        status, html = s.pages.get(url, (404, ''))[:2]
        content_type = s.pages.get(url, (0, '', 'text/html'))[2:] or ('text/html; charset=utf-8',)
        server_etag, server_lm = s.validators.get(url, (None, None))
        if status == 200 and etag and etag == server_etag:
            return 304, {}, ''
        resp_headers = {'content-type': content_type[0]}
        if server_etag:
            resp_headers['etag'] = server_etag
        if server_lm:
            resp_headers['last-modified'] = server_lm
        return status, resp_headers, html

    monkeypatch.setattr(crawler, 'http_get', fake_get)
    monkeypatch.setattr(crawler, 'parse_sitemap_urls', lambda root_url, robots_txt='': [u for u in s.pages if u != root])
    monkeypatch.setattr(crawler, 'archive_url', lambda url: {})
    monkeypatch.setattr(crawler, 'archivebox_available', lambda: False)
    s.robots = 'User-agent: *\nDisallow: /private'
    monkeypatch.setattr(crawler, 'fetch_robots', lambda root_url, user_agent=None: s.robots)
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


def test_crawled_versions_pass_verify(site):
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('first text of the page'))}
    site.crawl()
    site.pages[a] = (200, _page('second text of the page'))
    site.crawl()
    counts, failures = envelope.verify_all(site.id)
    assert failures == [] and counts['unsigned'] == 0 and counts['text_only'] == 0
    v1, v2 = _versions(site.id, a)
    assert v1['content_hash_chain'] in v2['envelope']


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


def test_crawl_status_from_counts():
    assert crawler.crawl_status({'fetched': 3, 'failed': 0}) == 'ok'
    assert crawler.crawl_status({'fetched': 0, 'failed': 0}) == 'ok'
    assert crawler.crawl_status({'fetched': 2, 'failed': 1}) == 'partial'
    assert crawler.crawl_status({'fetched': 0, 'failed': 2}) == 'error'


def _site_row(site_id):
    conn = db.get_conn()
    row = conn.execute('SELECT * FROM Sites WHERE id=?', (site_id,)).fetchone()
    conn.close()
    return row


def test_run_cycle_marks_a_site_whose_pages_all_fail(site):
    """It used to write status='ok' and a new last_crawled even when every
    fetch failed, so a broken watch looked the same as a quiet site."""
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('works at first'))}
    conn = db.get_conn()
    others = [r[0] for r in conn.execute('SELECT id FROM Sites WHERE active=1 AND id!=?', (site.id,))]
    conn.execute('UPDATE Sites SET active=0 WHERE id!=?', (site.id,))
    conn.commit()
    try:
        crawler.SiteWatcher().run_cycle()
        first = _site_row(site.id)
        assert first['status'] == 'ok' and first['last_crawled']
        # Homepage down too, so the result is the same whether or not the
        # homepage is itself a watched page (PR #8 makes it one).
        site.pages = {site.root: (503, ''), a: (503, '')}
        crawler.SiteWatcher().run_cycle()
        after = _site_row(site.id)
        assert after['status'] == 'error'
        assert after['last_crawled'] == first['last_crawled']
    finally:
        conn.executemany('UPDATE Sites SET active=1 WHERE id=?', [(i,) for i in others])
        conn.commit()
        conn.close()


def test_one_crawl_delay_per_request_without_archivebox(site, monkeypatch):
    """Without ArchiveBox each page used to wait the delay twice, plus a fixed
    extra second after storing a version."""
    a, b = site.root + '/a', site.root + '/b'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('alpha text')), b: (200, _page('beta text'))}
    conn = db.get_conn()
    conn.execute('UPDATE Sites SET crawl_delay=5 WHERE id=?', (site.id,))
    conn.commit()
    conn.close()
    slept = []
    monkeypatch.setattr(crawler.time, 'sleep', lambda secs: slept.append(secs))
    monkeypatch.setattr(crawler.time, 'time', lambda: 1000.0)
    site.crawl()
    # a full delay before every request but the first, and nothing else
    assert len(site.requests) >= 3
    assert slept == [5] * (len(site.requests) - 1)


def test_change_is_posted_to_the_webhook(site, monkeypatch):
    posts = []

    class Ok:
        status_code = 200

    monkeypatch.setattr(crawler.requests, 'post', lambda url, json, timeout: posts.append((url, json)) or Ok())
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('opening hours 8 to 5'))}
    monkeypatch.delenv('WPS_WEBHOOK_URL', raising=False)
    site.crawl()
    site.pages[a] = (200, _page('opening hours 9 to 5'))
    site.crawl()
    assert posts == []  # unset: nothing sent
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hooks.test/x')
    site.pages[a] = (200, _page('opening hours 10 to 5'))
    site.crawl()
    assert len(posts) == 1
    url, body = posts[0]
    assert url == 'http://hooks.test/x' and body['page_url'] == a
    assert '10 to 5' in body['added'] and '9 to 5' in body['removed']


def test_failing_webhook_does_not_fail_the_crawl(site, monkeypatch):
    def boom(url, json, timeout):
        raise OSError('connection refused')

    monkeypatch.setattr(crawler.requests, 'post', boom)
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hooks.test/x')
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('version one text'))}
    site.crawl()
    site.pages[a] = (200, _page('version two text'))
    site.crawl()
    assert len(_versions(site.id, a)) == 2 and len(_changes(site.id)) == 1


def test_non_html_responses_are_not_stored(site):
    pdf, txt = site.root + '/menu.pdf', site.root + '/notes.txt'
    site.pages = {site.root: (200, '<html></html>'),
                  pdf: (200, '%PDF-1.7 binary junk that is not a page', 'application/pdf'),
                  txt: (200, 'plain text notes\n if a<b that are worth keeping', 'text/plain; charset=utf-8')}
    site.crawl()
    assert _versions(site.id, pdf) == []
    assert [v['content_text'] for v in _versions(site.id, txt)] == ['plain text notes\nif a<b that are worth keeping']


def test_failed_change_write_leaves_no_half_stored_version(site):
    """Version and change were committed separately: if the change write failed,
    the version stayed, and the retry saw the same hash and never wrote a change."""
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('first wording here'))}
    site.crawl()
    site.pages[a] = (200, _page('second wording here'))
    conn = db.get_conn()
    conn.execute("CREATE TRIGGER fail_changes BEFORE INSERT ON Changes BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    conn.commit()
    try:
        with pytest.raises(Exception):
            site.crawl()
        assert len(_versions(site.id, a)) == 1
    finally:
        conn.execute('DROP TRIGGER fail_changes')
        conn.commit()
        conn.close()
    site.crawl()
    assert len(_versions(site.id, a)) == 2
    assert len(_changes(site.id)) == 1


def test_conditional_get_uses_the_servers_validators(site):
    """The crawler sent its own archived_at as If-Modified-Since. A server whose
    file date is older than that answered 304 for changed content."""
    a = site.root + '/a'
    old_date = 'Mon, 01 Jan 2024 00:00:00 GMT'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('menu v1 text'))}
    site.validators[a] = ('"v1"', old_date)
    site.crawl()
    first = [r for r in site.requests if r[0] == a]
    assert first == [(a, None, None)]  # nothing to compare yet: plain GET
    site.crawl()
    assert [r for r in site.requests if r[0] == a][-1] == (a, '"v1"', old_date)
    assert len(_versions(site.id, a)) == 1  # 304: unchanged
    site.pages[a] = (200, _page('menu v2 text'))
    site.validators[a] = ('"v2"', old_date)  # file date did not move
    site.crawl()
    assert len(_versions(site.id, a)) == 2


def test_no_validators_means_a_plain_get(site):
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('no validators here'))}
    site.crawl()
    site.crawl()
    assert [r for r in site.requests if r[0] == a] == [(a, None, None), (a, None, None)]


def test_robots_rules_are_refreshed_each_crawl(site):
    """Rules saved at add-site were used forever, so a path the site later
    disallowed kept being fetched."""
    art = site.root + '/article'
    site.pages = {site.root: (200, '<html></html>'), art: (200, _page('article body text'))}
    site.crawl()
    assert len(_versions(site.id, art)) == 1
    site.robots = 'User-agent: *\nDisallow: /article'
    site.pages[art] = (200, _page('article body changed'))
    before = len(site.requests)
    site.crawl()
    assert art not in [r[0] for r in site.requests[before:]]
    assert len(_versions(site.id, art)) == 1


def test_crawl_delay_only_from_our_group_and_capped():
    from urllib.robotparser import RobotFileParser
    p = RobotFileParser()
    p.parse('User-agent: SomeBot\nCrawl-delay: 30\n\nUser-agent: *\nCrawl-delay: 2\n'.splitlines())
    assert crawler.robots_crawl_delay(p, crawler.USER_AGENT) == 2
    p = RobotFileParser()
    p.parse('User-agent: *\nCrawl-delay: 86400\n'.splitlines())
    assert crawler.robots_crawl_delay(p, crawler.USER_AGENT) == crawler.MAX_CRAWL_DELAY
    p = RobotFileParser()
    p.parse(''.splitlines())
    assert crawler.robots_crawl_delay(p, crawler.USER_AGENT) is None


def test_fetch_robots_status_handling(monkeypatch):
    class R:
        def __init__(self, status, text=''):
            self.status_code, self.text = status, text

    for status, expected in ((200, 'User-agent: *\nDisallow: /x'), (404, ''), (403, 'User-agent: *\nDisallow: /'),
                             (503, None), (429, None)):
        monkeypatch.setattr(crawler.requests, 'get', lambda *a, **k: R(status, 'User-agent: *\nDisallow: /x'))
        assert crawler.fetch_robots('https://r.example') == expected, status


def test_saved_robots_rules_survive_an_unreachable_robots_txt(site):
    p = site.root + '/private/x'
    site.pages = {site.root: (200, '<html></html>'), p: (200, _page('secret'))}
    site.robots = None  # fetch_robots: could not be fetched
    site.crawl()
    assert _versions(site.id, p) == []
    assert _site_row(site.id)['robots_txt'] == 'User-agent: *\nDisallow: /private'


def _set_ignore(site_id, patterns):
    conn = db.get_conn()
    conn.execute('UPDATE Sites SET ignore_patterns=? WHERE id=?', (patterns, site_id))
    conn.commit()
    conn.close()


def test_ignored_text_is_not_a_change(site):
    a = site.root + '/a'
    body = 'Bread costs %s dollars today</p><p>Last updated: %s</p><p>%s views'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page(body % (4, 'Monday', 10)))}
    _set_ignore(site.id, 'Last updated: .*\n\n\\d+ views')
    site.crawl()
    assert 'Last updated: Monday' in _versions(site.id, a)[0]['content_text']  # stored whole
    site.pages[a] = (200, _page(body % (4, 'Tuesday', 11)))
    site.crawl()
    assert len(_versions(site.id, a)) == 1
    site.pages[a] = (200, _page(body % (6, 'Friday', 99)))
    site.crawl()
    assert len(_versions(site.id, a)) == 2
    change = _changes(site.id)[0]
    assert change['added_text'] == 'Bread costs 6 dollars today' and 'Monday' not in change['removed_text']
    # Dropping the patterns brings no change by itself while the page stays the same.
    _set_ignore(site.id, None)
    site.crawl()
    assert len(_versions(site.id, a)) == 2


def test_a_broken_ignore_pattern_does_not_stop_the_crawl(site):
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, _page('some words'))}
    _set_ignore(site.id, '(')
    site.crawl()
    assert len(_versions(site.id, a)) == 1


def test_a_price_table_beside_a_sidebar_is_watched(site):
    """The main-article extractor kept "Closed on Monday" and dropped the table,
    so the price could change without a trace."""
    a = site.root + '/prices'
    html = ('<html><body><nav>Home</nav><table><tr><td>Bread</td><td>$%d</td></tr></table>'
            '<div class="sidebar">Closed on Monday</div><script>var x</script></body></html>')
    site.pages = {site.root: (200, '<html></html>'), a: (200, html % 4)}
    site.crawl()
    assert _versions(site.id, a)[0]['content_text'] == 'Bread $4\nClosed on Monday'
    site.pages[a] = (200, html % 6)
    site.crawl()
    assert [(c['added_text'], c['removed_text']) for c in _changes(site.id)] == [('Bread $6', 'Bread $4')]


def test_main_article_mode_still_works(site):
    a = site.root + '/a'
    conn = db.get_conn()
    conn.execute('UPDATE Sites SET whole_page=0 WHERE id=?', (site.id,))
    conn.commit()
    conn.close()
    site.pages = {site.root: (200, '<html></html>'),
                  a: (200, '<html><body><div class="sidebar">Side note</div><article><p>%s</p></article></body></html>'
                      % ('A long enough main article, with commas, to win. ' * 10))}
    site.crawl()
    text = _versions(site.id, a)[0]['content_text']
    assert 'main article' in text and 'Side note' not in text


def test_a_new_selector_applies_to_a_page_that_did_not_change(site):
    a = site.root + '/a'
    site.pages = {site.root: (200, '<html></html>'), a: (200, '<p>Ad</p><p id="x">Wanted</p>')}
    site.validators[a] = ('"v1"', None)
    site.crawl()
    app.test_client().post('/site/%d/edit' % site.id, data={'active': 'on', 'css_selector': '#x'})
    site.crawl()
    assert [v['content_text'] for v in _versions(site.id, a)] == ['Ad\nWanted', 'Wanted']
    app.test_client().post('/site/%d/edit' % site.id, data={'active': 'on', 'crawl_delay': '5'})
    site.crawl()
    assert (a, '"v1"', None) in site.requests[-2:]
