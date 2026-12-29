"""Sites whose pages are loaded in a headless browser."""
import http.server
import threading

import pytest

from src import browser, crawler, db

JS_PAGE = b"""<html><body><div id="root">Loading</div><script>
fetch('/data').then(r => r.text()).then(t => { document.getElementById('root').innerHTML = '<p>' + t + '</p><a href="/two">two</a>' })
</script></body></html>"""


@pytest.fixture
def js_site(tmp_path, monkeypatch):
    """A local site whose text comes from /data. js_site.data is that text."""
    class Handler(http.server.BaseHTTPRequestHandler):
        data = 'Bread costs $4'

        def do_GET(self):
            if self.path == '/moved':
                self.send_response(302)
                self.send_header('Location', '/two')
                self.end_headers()
                return
            body, kind = {'/': (JS_PAGE, 'text/html'), '/data': (self.data.encode(), 'text/plain'),
                          '/two': (b'<p>Second page</p>', 'text/html'),
                          '/file.zip': (b'PK', 'application/zip')}.get(self.path, (b'', None))
            self.send_response(200 if kind else 404)
            self.send_header('Content-Type', kind or 'text/html')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Handler.root = 'http://127.0.0.1:%d' % server.server_port
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'b.db')
    monkeypatch.setattr(crawler.time, 'sleep', lambda s: None)
    db.init_db()
    yield Handler
    server.shutdown()


def _all(sql):
    conn = db.get_conn()
    rows = [tuple(r) for r in conn.execute(sql).fetchall()]
    conn.close()
    return rows


def _needs_browser():
    pytest.importorskip('playwright')
    try:
        with browser.Browser('test'):
            pass
    except browser.BrowserMissing as e:
        pytest.skip(str(e))


def test_text_and_links_drawn_by_javascript_are_watched(js_site):
    _needs_browser()
    crawler.SiteWatcher().add_site(js_site.root, use_browser=True)
    crawler.SiteWatcher().run_cycle()
    assert dict(_all('SELECT p.url, v.content_text FROM PageVersions v JOIN Pages p ON p.id=v.page_id')) == {
        js_site.root: 'Bread costs $4\ntwo', js_site.root + '/two': 'Second page'}
    js_site.data = 'Bread costs $6'
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT added_text, removed_text FROM Changes') == [('Bread costs $6', 'Bread costs $4')]


def test_browser_answers_like_the_plain_client(js_site, monkeypatch):
    _needs_browser()
    with browser.Browser('test') as b:
        assert b.get(js_site.root + '/missing')[0] == 404
        assert b.get('http://127.0.0.1:9/')[0] == 0
        status, headers, text = b.get(js_site.root + '/file.zip')
        assert (status, text) == (200, '') and not crawler.is_text_page(headers['content-type'])
        assert b.get(js_site.root + '/data')[2] == 'Bread costs $4'
        # A public site: requests into the private network are cut off.
        monkeypatch.setattr(b, '_is_private', lambda url: '/data' in url)
        assert 'Bread' not in b.get(js_site.root)[2]
        # So is a redirect into it.
        monkeypatch.setattr(b, '_is_private', lambda url: '/two' in url)
        assert b.get(js_site.root + '/moved') == (0, {}, '')


def test_a_missing_browser_is_said_on_the_page(js_site, monkeypatch):
    def missing(self):
        raise browser.BrowserMissing('playwright is not installed')

    monkeypatch.setattr(browser.Browser, '__enter__', missing)
    crawler.SiteWatcher().add_site(js_site.root, use_browser=True)
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT status FROM Pages') == [('failed (playwright is not installed)',)]
    assert _all('SELECT status FROM Sites') == [('error',)]
