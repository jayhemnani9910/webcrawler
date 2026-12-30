"""Sites whose pages are loaded in a headless browser."""
import base64
import http.server
import threading
import time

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
        asked, pages, errors, wait = [], {}, {}, {}
        login, logins = None, set()

        def do_GET(self):
            self.asked.append(self.headers['Host'].partition(':')[0] + self.path)
            sent = self.headers.get('Authorization')
            if sent:
                self.logins.add(self.headers['Host'].partition(':')[0])
            if self.login and self.headers['Host'].startswith('127.') and sent != 'Basic ' + base64.b64encode(self.login).decode():
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Basic realm="x"')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if self.path == '/moved':
                self.send_response(302)
                self.send_header('Location', '/two')
                self.end_headers()
                return
            if self.path == '/hop':
                self.send_response(302)
                self.send_header('Location', self.root.replace('127.0.0.1', 'localhost') + '/two')
                self.end_headers()
                return
            body, kind = {**self.pages, '/loop': (b'<p>x</p><script>onload = () => setTimeout(() => { while (1); }, 300)</script>', 'text/html'),
                          '/spa': (b'<p>List</p><script>history.replaceState(null, "", "/two")</script>', 'text/html'),
                          '/moves': (b'<p>Public</p><script>onload = () => setTimeout(() => { location = "/hop" }, 200)</script>', 'text/html'),
                          '/': (JS_PAGE, 'text/html'), '/data': (self.data.encode(), 'text/plain'),
                          '/two': (b'<p>Second page</p>', 'text/html'),
                          '/file.zip': (b'PK', 'application/zip')}.get(self.path, (b'', None))
            time.sleep(self.wait.get(self.path, 0))
            body = self.errors.get(self.path, body)
            self.send_response(200 if kind else 404)
            self.send_header('Content-Type', kind or 'text/html')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(browser, 'QUIET_MS', 400)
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


def test_a_page_stuck_in_a_loop_is_given_up(js_site, monkeypatch):
    _needs_browser()
    monkeypatch.setattr(browser, 'SETTLE_TIMEOUT_MS', 600)
    monkeypatch.setattr(browser, 'READ_TIMEOUT_MS', 1500)
    with browser.Browser('test') as b:
        assert b.get(js_site.root + '/loop')[0] == 0
        assert 'Second page' in b.get(js_site.root + '/two')[2]


def test_a_script_cannot_move_a_public_page_to_a_private_one(js_site, monkeypatch):
    """127.0.0.1 plays the public site here, localhost the private one."""
    _needs_browser()
    monkeypatch.setattr(browser, 'is_private', lambda url: '//localhost' in url)
    with browser.Browser('test') as b:
        assert b.get(js_site.root + '/two')[0] == 200
        assert b.get(js_site.root + '/moves') == (0, {}, '')


def test_a_rewritten_address_bar_is_not_a_redirect(js_site):
    _needs_browser()
    with browser.Browser('test') as b:
        assert b.get(js_site.root + '/spa')[1]['x-final-url'] == js_site.root + '/spa'
        assert b.get(js_site.root + '/moved')[1]['x-final-url'] == js_site.root + '/two'


def test_scripts_of_a_public_page_cannot_reach_this_network(js_site):
    _needs_browser()
    port = js_site.root.rpartition(':')[2]
    page = ('<p>Public</p><script>window.open("http://127.0.0.1:%s/two"); new WebSocket("ws://127.0.0.1:%s/ws");'
            'fetch("http://127.0.0.1:%s/data").catch(() => 0)</script>' % (port, port, port))
    js_site.pages = {'/bad': (page.encode(), 'text/html')}
    js_site.asked = []
    with browser.Browser('test') as b:
        b._private = {'localhost': False, '127.0.0.1': True}
        assert b.get('http://localhost:%s/bad' % port)[0] == 200
        assert not [a for a in js_site.asked if a.startswith('127.0.0.1')]
        # A private site you watch may do all of it.
        b._private = {'localhost': True, '127.0.0.1': True}
        b.get('http://localhost:%s/bad' % port)
        assert {'127.0.0.1/ws', '127.0.0.1/data'} <= set(js_site.asked)
        assert b._context.pages == []


def test_odd_pages_in_the_browser(js_site, monkeypatch):
    _needs_browser()
    js_site.pages = {'/half': (b'<p id="p"></p><script>p.textContent = "Hi " + "\\ud83d"</script>', 'text/html'),
                     '/big': (b'<p id="p"></p><script>p.textContent = "x".repeat(3000)</script>', 'text/html')}
    monkeypatch.setattr(browser, 'MAX_BODY_BYTES', 2000)
    with browser.Browser('test') as b:
        assert 'Hi ?' in b.get(js_site.root + '/half')[2]
        assert b.get(js_site.root + '/big')[::2] == (200, '')


def _page(js_site, path, body):
    js_site.pages = {**js_site.pages, path: (body.encode(), 'text/html')}


def test_the_page_on_screen_counts_not_the_first_answer(js_site):
    _needs_browser()
    js_site.pages = {}
    _page(js_site, '/gone', '<p>Price 5</p><script>location.href = "/nothing"</script>')
    _page(js_site, '/dead', '<p>Price 5</p><script>location.href = "http://127.0.0.1:9/"</script>')
    _page(js_site, '/late', '<p id="p">Loading</p><script>setTimeout(() => { p.textContent = "Price 6" }, 200)</script>')
    _page(js_site, '/shadow', '<x-price></x-price><script>document.querySelector("x-price").attachShadow({mode: "open"}).innerHTML = "<b>Price 7</b>"</script>')
    with browser.Browser('test') as b:
        assert b.get(js_site.root + '/gone')[0] == 404
        assert b.get(js_site.root + '/dead') == (0, {}, '')
        assert 'Price 6' in b.get(js_site.root + '/late')[2]
        from src import utils
        assert utils.extract_page_text(b.get(js_site.root + '/shadow')[2]) == 'Price 7'


def test_a_picture_that_never_comes_does_not_fail_the_page(js_site, monkeypatch):
    _needs_browser()
    import socket
    with socket.create_server(('127.0.0.1', 0)) as silent:  # takes connections, never answers
        js_site.pages = {}
        _page(js_site, '/pic', '<p>Price 5</p><img src="http://127.0.0.1:%d/x.png">' % silent.getsockname()[1])
        with browser.Browser('test') as b:
            assert 'Price 5' in b.get(js_site.root + '/pic')[2]


def test_a_browser_that_hangs_is_replaced(js_site, monkeypatch):
    _needs_browser()
    with browser.Browser('test') as b:
        monkeypatch.setattr(browser, 'GET_SECONDS', 1)
        with monkeypatch.context() as m:
            m.setattr(b, '_settle', lambda page, waiting: page.wait_for_timeout(60_000))
            started = time.monotonic()
            assert b.get(js_site.root + '/two') == (0, {}, '')
            assert time.monotonic() - started < 20
        monkeypatch.setattr(browser, 'GET_SECONDS', 60)
        assert 'Second page' in b.get(js_site.root + '/two')[2]


def test_late_answers_and_rewritten_addresses(js_site):
    _needs_browser()
    show = 'fetch("/slow").then(r => r.text()).then(t => { p.textContent = t })'
    js_site.pages = {'/slow': (b'Price 10', 'text/plain')}
    _page(js_site, '/refresh', '<meta http-equiv="refresh" content="0.2;url=/api"><p>Wait</p>')
    _page(js_site, '/api', '<p id="p">Loading</p><script>setTimeout(() => { %s }, 200)</script>' % show)
    _page(js_site, '/?/app', '<p>App</p><script>history.replaceState(null, "", "/app")</script>')
    js_site.errors = {'/app': b'<script>location.replace("/?/app")</script>'}
    js_site.wait = {'/slow': 1.2}
    with browser.Browser('test') as b:
        assert 'Price 10' in b.get(js_site.root + '/refresh')[2]
        status, headers, html = b.get(js_site.root + '/app')  # as on GitHub Pages
        assert status == 200 and 'App' in html and headers['x-final-url'] == js_site.root + '/app'


def test_plain_text_without_a_charset(js_site):
    _needs_browser()
    js_site.pages = {'/t.txt': ('Café 5 €'.encode(), 'text/plain'), '/l.txt': ('Café'.encode('latin-1'), 'text/plain; charset=iso-8859-1')}
    with browser.Browser('test') as b:
        assert b.get(js_site.root + '/t.txt')[2] == 'Café 5 €'
        assert b.get(js_site.root + '/l.txt')[2] == 'Café'


def test_what_one_page_keeps_does_not_reach_the_next(js_site):
    _needs_browser()
    script = '<p id="n"></p><script>localStorage.n = +(localStorage.n || 0) + 1; document.cookie = "seen=1"; document.getElementById("n").textContent = "Read " + localStorage.n</script>'
    js_site.pages['/meter'] = (script.encode(), 'text/html')
    with browser.Browser('test') as b:
        for _ in range(2):
            assert 'Read 1<' in b.get(js_site.root + '/meter')[2]
        assert len(b._browser.contexts) == 0


def test_a_page_cannot_lie_about_its_size(js_site, monkeypatch):
    _needs_browser()
    monkeypatch.setattr(browser, 'MAX_BODY_BYTES', 100_000)
    lie = '<p>x</p><script>Object.defineProperty(document.documentElement, "outerHTML", {get: () => (%s)})</script>'
    js_site.pages['/object'] = ((lie % '{length: 1, a: "y".repeat(1e6)}').encode(), 'text/html')
    js_site.pages['/text'] = ((lie % '"y".repeat(1e6)').encode(), 'text/html')
    with browser.Browser('test') as b:
        assert b.get(js_site.root + '/object')[2] == '[object Object]'
        assert b.get(js_site.root + '/text')[2] == ''
        assert 'Second page' in b.get(js_site.root + '/two')[2]


def test_a_page_behind_a_login_loads_its_data(js_site):
    _needs_browser()
    js_site.login = b'Bob:p@:w'
    js_site.pages['/text'] = (b'Plain text', 'text/plain')
    root = js_site.root.replace('://', '://Bob:p%40:w@')
    with browser.Browser('test') as b:
        status, headers, html = b.get(root + '/')
        assert status == 200 and 'Bread costs $4' in html and headers[browser.FINAL_URL] == root + '/'
        assert 'Plain text' in b.get(root + '/text')[2]
        assert 'Second page' in b.get(root + '/hop')[2]
        assert js_site.logins == {'127.0.0.1'}  # not to the host it redirected to
        assert b.get(js_site.root.replace('://', '://Bob:wrong@') + '/')[0] == 401
        assert b.get(js_site.root + '/')[0] == 401


def test_the_login_is_for_the_address_as_chrome_spells_it(monkeypatch):
    _needs_browser()
    given = []
    with browser.Browser('test') as b:
        monkeypatch.setattr(b._browser, 'new_context', lambda **k: given.append(k['http_credentials']) or 1 / 0)
        monkeypatch.setattr(b, '_restart', lambda: None)
        for url in ('http://u:p@Host.example:80/a', 'https://u:p@host.example:443/', 'http://u:p@münchen.example:8080/', 'http://host.example/'):
            b.get(url)
    assert [g and g['origin'] for g in given] == ['http://host.example', 'https://host.example', 'http://xn--mnchen-3ya.example:8080', None]


@pytest.mark.parametrize('own, chrome, said', [
    ("Executable doesn't exist at /x", "Chromium distribution 'chrome' is not found at /opt", 'no browser found'),
    ('error while loading shared libraries: libnss3.so', "Chromium distribution 'chrome' is not found at /opt", 'does not start'),
    ("Executable doesn't exist at /x", 'Target closed: no usable sandbox', 'does not start')])
def test_a_browser_that_does_not_start_is_not_called_missing(caplog, own, chrome, said):
    error = pytest.importorskip('playwright.sync_api').Error

    class Chromium:
        def launch(self, channel=None, args=None):
            raise error(chrome if channel else own)
    b = browser.Browser('test')
    b._playwright = type('P', (), {'chromium': Chromium()})
    with pytest.raises(browser.BrowserMissing, match=said):
        b._launch()
    assert [cause in caplog.text for cause in ('libnss3', 'no usable sandbox')] == ['libnss3' in own, 'sandbox' in chrome]
