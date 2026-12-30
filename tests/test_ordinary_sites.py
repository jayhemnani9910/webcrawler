"""Ordinary use, from the web server to the report: made-up sites, a few days of edits
each, and by hand what must be reported. Nothing missed, nothing invented.

A rule for how some website behaves has to keep all of these right."""
import http.server
import itertools
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from src import crawler, db
from src.envelope import verify_all


def page(title, *body):
    menu = '<nav><a href="/">Home</a> <a href="/about">About</a></nav>'
    return '<html><head><title>%s</title></head><body>%s<h1>%s</h1>%s<footer>Example Ltd</footer></body></html>' % (
        title, menu, title, '\n'.join(body))


def moved(to):
    return 301, {'Location': to}, ''


GONE = (404, {}, page('Not found'))
DOWN = (503, {}, 'Back soon')
ABOUT = page('About', '<p>Who we are.</p>')


def shop():
    def item(name, price, stock, care='Wipe with a dry cloth.'):
        return page(name, '<div class="price">$%s</div><span>Oak</span><span>%s</span>' % (price, stock),
                    '<img src="/%s.jpg">' % name, '<div id="care" style="display:none"><p>%s</p></div>' % care,
                    '<a rel="nofollow" href="/?add-to-cart=7">Add to cart</a>')

    def front(*names):
        return page('Shop', '<ul>%s</ul>' % ''.join('<li><a href="/%s">%s</a></li>' % (n, n) for n in names))
    return {'/': front('table', 'chair', 'lamp'), '/about': ABOUT, '/table': item('table', 90, 'In stock'),
            '/chair': item('chair', 40, 'In stock'), '/lamp': item('lamp', 15, 'In stock')}, [
        ('a price and the stock', {'/table': item('table', 80, 'In stock'), '/chair': item('chair', 40, 'Sold out')},
         {'/table': ('$90', '$80'), '/chair': ('Oak In stock', 'Oak Sold out')}, []),
        ('text in a closed tab', {'/table': item('table', 80, 'In stock', 'Oil it once a year.')},
         {'/table': ('Wipe with a dry cloth.', 'Oil it once a year.')}, []),
        ('a new product, and one no longer sold', {'/': front('table', 'chair', 'sofa'), '/sofa': item('sofa', 300, 'In stock'), '/lamp': GONE},
         {'/': ('lamp', 'sofa')}, ['/lamp']),
    ]


def blog():
    def post(title, text, comments=()):
        return page(title, '<article><p>%s</p></article>' % text, ''.join('<p>%s</p>' % c for c in comments))

    def front(*posts):
        return page('Blog', ''.join('<h2><a href="/%s">%s</a></h2>' % p for p in posts))
    first, second = ('first-post', 'First post'), ('second-post', 'Second post')
    return {'/': front(first), '/about': ABOUT, '/first-post': post('First post', 'Helo world.')}, [
        ('a typo', {'/first-post': post('First post', 'Hello world.')}, {'/first-post': ('Helo world.', 'Hello world.')}, []),
        ('a new post', {'/': front(second, first), '/second-post': post('Second post', 'More.')}, {'/': ('', 'Second post')}, []),
        ('a comment', {'/second-post': post('Second post', 'More.', ['Nice one'])}, {'/second-post': ('', 'Nice one')}, []),
        ('a post under a new address', {'/': front(('hello', 'First post'), second), '/hello': post('First post', 'Hello world.'),
                                        '/first-post': moved('/hello')},
         {'/': ('Second post', 'Second post')}, ['/first-post']),
    ]


def docs():
    def guide(version, *rows):
        return page('Install', '<pre>pip install tool==%s\ntool --init</pre>' % version,
                    '<table><tr><th>Option</th><th>Default</th></tr>%s</table>' % ''.join(
                        '<tr><td>%s</td><td>%s</td></tr>' % r for r in rows))
    front = page('Docs', '<a href="/install">Install</a><a href="/files/manual.pdf">Manual</a>')
    pdf = 200, {'Content-Type': 'application/pdf'}, '%PDF-1.4'
    return {'/': front, '/about': ABOUT, '/files/manual.pdf': pdf, '/install': guide('1.0', ('port', 80), ('host', 'local'))}, [
        ('a release', {'/install': guide('1.1', ('port', 80), ('host', 'local'))},
         {'/install': ('pip install tool==1.0', 'pip install tool==1.1')}, []),
        ('a default and a new row', {'/install': guide('1.1', ('port', 8080), ('host', 'local'), ('log', 'off'))},
         {'/install': ('port 80', 'port 8080\nlog off')}, []),
    ]


def forum():
    sid = itertools.count()

    def front(*topics):  # a new session id in every link, for every visitor
        def answer():
            return page('Forum', ''.join('<p><a href="/viewtopic.php?t=%d&sid=%032x">%s</a></p>' % (t, next(sid), name) for t, name in topics))
        return answer

    def topic(name, *posts):  # counts its own visitors
        return lambda: page(name, ''.join('<div>%s</div>' % p for p in posts), '<p>%d views</p>' % next(sid))
    return {'/': front((1, 'Hello')), '/about': ABOUT, '/viewtopic.php?t=1': topic('Hello', 'Welcome all')}, [
        ('a reply', {'/viewtopic.php?t=1': topic('Hello', 'Welcome all', 'Thanks!')}, {'/viewtopic.php?t=1': ('', 'Thanks!')}, []),
        ('a new topic', {'/': front((2, 'Rules'), (1, 'Hello')), '/viewtopic.php?t=2': topic('Rules', 'Be kind')}, {'/': ('', 'Rules')}, []),
    ]


def status_page():
    clock = itertools.count()

    def front(state, *incidents):
        return lambda: page('Status', '<p>%s</p>' % state, '<p>Updated %d seconds ago</p>' % next(clock), ''.join('<p>%s</p>' % i for i in incidents))
    fine = front('All systems work')
    return {'/': fine, '/about': ABOUT}, [
        ('an incident', {'/': front('Mail is slow', 'We are looking into it.')},
         {'/': ('All systems work', 'Mail is slow\nWe are looking into it.')}, []),
        ('the site itself is down', {'/': DOWN, '/about': DOWN}, {}, []),
        ('back, and solved', {'/': fine, '/about': ABOUT}, {'/': ('Mail is slow\nWe are looking into it.', 'All systems work')}, []),
    ]


def news():
    def front(*heads):
        return page('News', ''.join('<div><h3><a href="/%s">%s</a></h3><img src="/%s.jpg?v=%d"></div>' % (
            h.split()[0].lower(), h, h.split()[0].lower(), len(heads)) for h in heads))

    def story(head, text):
        return page(head, '<p>%s</p>' % text)
    return {'/': front('Rain today', 'Bridge opens'), '/about': ABOUT, '/rain': story('Rain today', 'It rains.'),
            '/bridge': story('Bridge opens', 'At noon.')}, [
        ('a new head line on top', {'/': front('Vote counted', 'Rain today', 'Bridge opens'), '/vote': story('Vote counted', 'By hand.')},
         {'/': ('', 'Vote counted')}, []),
        ('a correction', {'/bridge': story('Bridge opens', 'At one.')}, {'/bridge': ('At noon.', 'At one.')}, []),
        ('a whole new design', {p: t.replace('<h1>', '<header><h1>').replace('</h1>', '</h1></header>').replace('<p>', '<div class="t">').replace('</p>', '</div>')
                                for p, t in {'/about': ABOUT, '/rain': story('Rain today', 'It rains.')}.items()}, {}, []),
    ]


def latin1():
    def menu(price, dish='Crème brûlée'):
        return 200, {'Content-Type': 'text/html; charset=iso-8859-1'}, page('Café', '<p>%s %s</p>' % (dish, price)).encode('cp1252')
    return {'/': menu('5 €'), '/about': ABOUT}, [
        ('a price', {'/': menu('6 €')}, {'/': ('Crème brûlée 5 €', 'Crème brûlée 6 €')}, []),
        ('an accent', {'/': menu('6 €', 'Creme brûlée')}, {'/': ('Crème brûlée 6 €', 'Creme brûlée 6 €')}, []),
        ('and another', {'/': menu('6 €', 'Creme brulée à la carte')}, {'/': ('Creme brûlée 6 €', 'Creme brulée à la carte 6 €')}, []),
        ('one letter', {'/': menu('6 €', 'Creme brulée á la carte')}, {'/': ('Creme brulée à la carte 6 €', 'Creme brulée á la carte 6 €')}, []),
    ]


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Serves a dict of pages, with ETags; and collects what the webhook is told."""
    servers = []

    def start(pages):
        class Site(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                key = self.path.partition('&sid=')[0]
                answer = pages.get(key, GONE)
                answer = answer() if callable(answer) else answer
                status, headers, body = answer if isinstance(answer, tuple) else (200, {}, answer)
                body = body if isinstance(body, bytes) else body.encode()
                etag = '"%x"' % (hash(body) & 0xffffffff)
                if status == 200 and self.headers.get('If-None-Match') == etag:
                    status, body = 304, b''
                self.send_response(status)
                for name, value in {'Content-Type': 'text/html; charset=utf-8', 'ETag': etag, **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        servers.append(http.server.ThreadingHTTPServer(('127.0.0.1', 0), Site))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        return 'http://127.0.0.1:%d' % servers[-1].server_port
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'sites.db')
    monkeypatch.setattr(crawler.time, 'sleep', lambda s: None)
    db.init_db()
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


# The days on which a page shows a picture it did not have.
NEW_IMAGES = {'a new head line on top': ['/vote.jpg?v=3']}


def new_images(root):
    return [url[len(root):] for r in db.recent_changes(limit=1000)[::-1] for url in json.loads(r['new_image_urls'])]


def crawl(monkeypatch, root):
    """One crawl as ({path: (removed, added)}, [paths that are gone])."""
    events = []
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hook.example')
    monkeypatch.setattr(crawler, '_post_webhook', lambda event: events.append(event) or True)
    before = max((r['id'] for r in db.recent_changes(limit=1)), default=0)
    crawler.SiteWatcher().run_cycle()

    def path(url):
        return url[len(root):].partition('&sid=')[0] or '/'
    changes = {path(r['url']): (r['removed_text'], r['added_text']) for r in db.recent_changes(limit=1000) if r['id'] > before}
    assert len(changes) == max((r['id'] for r in db.recent_changes(limit=1)), default=0) - before
    assert {path(e['page_url']): (e['removed'], e['added']) for e in events if e['event'] == 'changed'} == changes
    return changes, [path(e['page_url']) for e in events if e['event'] == 'gone']


@pytest.mark.parametrize('site', [shop, blog, docs, forum, status_page, news, latin1])
def test_days_of_a_site(site, serve, monkeypatch):
    pages, days = site()
    root = serve(pages)
    site_id = crawler.SiteWatcher().add_site(root)
    conn = db.get_conn()
    conn.execute("UPDATE Sites SET ignore_patterns='Updated .* ago\n\\d+ views' WHERE id=?", (site_id,))
    conn.commit()
    conn.close()
    assert crawl(monkeypatch, root) == ({}, [])
    assert crawl(monkeypatch, root) == ({}, [])  # a day without an edit
    for what, edits, changes, gone in days:
        pages.update(edits)
        assert crawl(monkeypatch, root) == (changes, gone), what
        assert crawl(monkeypatch, root) == ({}, []), 'the day after ' + what
    assert new_images(root) == [url for day in days for url in NEW_IMAGES.get(day[0], [])]
    conn = db.get_conn()
    unread = [r[0][len(root):].partition('&sid=')[0] for r in conn.execute("SELECT url FROM Pages WHERE status!='archived'")]
    status = conn.execute('SELECT status FROM Sites').fetchone()[0]
    conn.close()
    assert sorted(unread) == sorted(sum((day[3] for day in days), []) + (['/files/manual.pdf'] if site is docs else [])) and status == 'ok'
    counts, failures = verify_all()
    assert counts['checked'] >= len(days) and not failures


def test_a_database_of_december(serve, monkeypatch):
    """Made by the version before signed records, which read the main article only and
    took "£5" for "Â£5" on pages that name their charset in a <meta> alone."""
    def text(price, extra=''):
        return 200, {'Content-Type': 'text/html'}, (
            '<html><head><meta charset="utf-8"><title>Bakery</title></head><body><article><h1>Bakery</h1><p>A loaf of sourdough bread costs %s'
            ' today, and it is baked in our own stone oven, every single morning.</p><p>We are open from eight, Monday to Saturday, and closed'
            ' on Sunday, so come early.</p>%s</article><a href="/visit">Visit</a></body></html>' % (price, extra))
    pages = {'/': text('£5'), '/visit': text('nothing', '<p>Second street on the left.</p>')}
    root = serve(pages)
    db.DB_PATH.unlink()
    conn = sqlite3.connect(db.DB_PATH)
    conn.executescript((Path(__file__).parent / 'data' / 'december.sql').read_text().replace('http://127.0.0.1:1', root))
    conn.close()
    db.init_db()
    assert crawl(monkeypatch, root) == ({}, [])
    assert db.search_counts('sourdough')[0] and len(db.recent_changes()) == 1  # the one it had found itself
    pages['/'] = text('£6')
    changes, gone = crawl(monkeypatch, root)
    (removed, added), = changes.values()
    assert '£5' in removed and '£6' in added and not gone
