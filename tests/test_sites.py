"""Adding, naming and removing sites; what a crawl says about each page."""
import base64
import http.server
import itertools
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

import pytest

from src import crawler, db, utils
from src import main as main_module
from src.ui import app


def _html(text):
    return '<html><body><p>%s</p></body></html>' % text


@pytest.fixture
def web(tmp_path, monkeypatch):
    """An empty database and a fake web: web[url] = (status, html). A missing url is a 404."""
    pages = {}
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 's.db')
    monkeypatch.setattr(crawler, 'http_get', lambda url, **k: (*pages.get(url, (404, ''))[:1], {'content-type': 'text/html', **dict([('x-final-url', pages[url][2])] if len(pages.get(url, ())) > 2 else [])},
                                                         pages.get(url, (404, ''))[1]))
    monkeypatch.setattr(crawler, 'fetch_robots', lambda *a: pages.get('robots', ''))
    monkeypatch.setattr(crawler, 'parse_sitemap_urls', lambda *_: [])
    monkeypatch.setattr(crawler, 'archivebox_available', lambda: False)
    monkeypatch.setattr(crawler.time, 'sleep', lambda s: None)
    db.init_db()
    return pages


def _all(sql, *params):
    conn = db.get_conn()
    rows = [tuple(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return rows


def _cli(monkeypatch, *args):
    monkeypatch.setattr(sys, 'argv', ['main', *args])
    main_module.main()


def test_the_same_site_typed_differently_is_one_site(web):
    sw = crawler.SiteWatcher()
    first = sw.add_site('example.com')
    for other in ('https://example.com/', 'https://EXAMPLE.com', 'https://www.example.com', 'https://example.com/#top'):
        assert sw.add_site(other) == first
    assert _all('SELECT normalized_root FROM Sites') == [('https://example.com',)]


def test_www_is_kept_when_typed(web):
    """It used to be cut off, and sites that answer only on www. could not be read."""
    root = 'https://www.only.example'
    web[root] = (200, _html('Hello') + '<a href="/a#x">a</a><a href="/a#y">a</a><a href="https://only.example/b">b</a>')
    crawler.SiteWatcher().add_site(root)
    assert {u for u, in _all('SELECT url FROM Pages')} == {root, root + '/a', 'https://only.example/b'}


@pytest.mark.parametrize('bad', ['', 'https://', 'ftp://x.example', 'two words', 'http://x.example:port', 'javascript://x'])
def test_a_bad_address_is_refused(web, monkeypatch, bad):
    with pytest.raises(SystemExit) as e:
        _cli(monkeypatch, 'add-site', bad)
    assert 'add-site' in str(e.value.code)
    assert _all('SELECT * FROM Sites') == []


def test_only_page_watches_one_page(web, monkeypatch, capsys):
    page = 'https://shop.example/item/5'
    web['https://shop.example'] = (200, _html('Shop') + '<a href="/other">o</a>')
    web[page] = (200, _html('Lamp $40') + '<a href="/item/6">next</a>')
    _cli(monkeypatch, 'add-site', page, '--only-page')
    assert 'watching https://shop.example/item/5, 1 page found' in capsys.readouterr().out
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT url, status FROM Pages') == [(page, 'archived')]
    assert page in app.test_client().get('/').get_data(as_text=True)
    # The whole site can be watched next to it, and says that it is the whole site.
    _cli(monkeypatch, 'add-site', 'https://shop.example/item/5/')
    assert '--only-page' in capsys.readouterr().out
    assert len(_all('SELECT id FROM Sites')) == 2
    with pytest.raises(ValueError, match='already watched'):
        crawler.SiteWatcher().add_site('https://shop.example/item/5/', only_page=True)


def test_remove_site_leaves_nothing_of_it_and_nothing_else_missing(web, monkeypatch, capsys):
    sw = crawler.SiteWatcher()
    ids = []
    for name in ('one', 'two'):
        root = 'https://%s.example' % name
        web[root] = (200, _html('RemoveMarker first'))
        ids.append(sw.add_site(root))
    sw.run_cycle()
    for name in ('one', 'two'):
        web['https://%s.example' % name] = (200, _html('RemoveMarker second'))
    sw.run_cycle()
    assert len(_all('SELECT * FROM Changes')) == 2
    monkeypatch.setattr('builtins.input', lambda q: 'n')
    with pytest.raises(SystemExit):
        _cli(monkeypatch, 'remove-site', str(ids[0]))
    assert len(_all('SELECT * FROM Sites')) == 2
    _cli(monkeypatch, 'remove-site', str(ids[0]), '--yes')
    assert 'removed https://one.example: 1 pages, 2 versions' in capsys.readouterr().out
    assert [len(_all('SELECT * FROM ' + t)) for t in ('Sites', 'Pages', 'PageVersions', 'Changes', 'PageVersionsFTS')] == [1, 1, 2, 1, 2]
    assert _all('PRAGMA foreign_key_check') == []
    assert {r['site_id'] for r in db.search_page_versions('RemoveMarker')} == {ids[1]}
    with pytest.raises(SystemExit):
        _cli(monkeypatch, 'remove-site', '99', '--yes')


def test_a_dead_link_does_not_make_a_site_partial(web, monkeypatch, capsys):
    root = 'https://mixed.example'
    web[root] = (200, _html('Home') + ''.join('<a href="/%s">x</a>' % p for p in ('dead', 'shell', 'secret')))
    web[root + '/shell'] = (200, '<html><body><div id="root"></div><script>x</script></body></html>')
    web['robots'] = 'User-agent: *\nDisallow: /secret'
    site_id = crawler.SiteWatcher().add_site(root)
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT status FROM Sites') == [('ok',)]
    assert dict(_all('SELECT url, status FROM Pages')) == {
        root: 'archived', root + '/dead': 'gone (404)', root + '/shell': 'no text', root + '/secret': 'blocked by robots.txt'}
    assert len(_all('SELECT * FROM PageVersions')) == 1  # no blank version of /shell
    body = app.test_client().get('/site/%d' % site_id).get_data(as_text=True)
    assert 'gone (404)' in body and 'Load this site in a browser' in body
    _cli(monkeypatch, 'status')
    assert '1 gone (404)' in capsys.readouterr().out
    # It comes back: read and stored like any other page.
    web[root + '/dead'] = (200, _html('Alive again'))
    crawler.SiteWatcher().run_cycle()
    assert dict(_all('SELECT url, status FROM Pages'))[root + '/dead'] == 'archived'


def test_a_page_that_goes_blank_is_not_a_change(web):
    root = 'https://blank.example'
    web[root] = (200, _html('Words'))
    crawler.SiteWatcher().add_site(root)
    crawler.SiteWatcher().run_cycle()
    web[root] = (200, '<html><body></body></html>')
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT status FROM Sites') == [('error',)]
    web[root] = (200, _html('Words'))
    crawler.SiteWatcher().run_cycle()
    assert len(_all('SELECT * FROM PageVersions')) == 1 and _all('SELECT * FROM Changes') == []


def test_a_disallowed_homepage_does_not_stop_the_other_pages(web):
    root = 'https://closed.example'
    web[root] = (200, _html('Home') + '<a href="/open">o</a>')
    web[root + '/open'] = (200, _html('Open page'))
    crawler.SiteWatcher().add_site(root)
    web['robots'] = 'User-agent: *\nAllow: /open\nDisallow: /'
    crawler.SiteWatcher().run_cycle()
    assert dict(_all('SELECT url, status FROM Pages')) == {root: 'blocked by robots.txt', root + '/open': 'archived'}
    web['robots'] = 'User-agent: *\nDisallow: /'
    before = _all('SELECT last_crawled FROM Sites')
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT status FROM Sites') == [('blocked',)] and _all('SELECT last_crawled FROM Sites') == before


def test_clean_site_url():
    assert utils.clean_site_url(' localhost:8000/a#b ') == 'https://localhost:8000/a'
    assert utils.clean_site_url('http://x.example') == 'http://x.example'


def test_empty_database_says_what_to_do(web, monkeypatch, capsys):
    assert 'add-site' in app.test_client().get('/').get_data(as_text=True)
    _cli(monkeypatch, 'status')
    assert 'add-site' in capsys.readouterr().out
    _cli(monkeypatch)
    assert 'usage' in capsys.readouterr().out
    with pytest.raises(SystemExit):
        _cli(monkeypatch, 'search', ' ')


def test_webhook_says_once_when_a_page_is_gone(web, monkeypatch):
    posts = []
    monkeypatch.setattr(crawler, 'notify_change', posts.append)
    root = 'https://gone.example'
    web[root] = (200, _html('Home') + '<a href="/a">a</a>')
    web[root + '/a'] = (200, _html('Here for now'))
    crawler.SiteWatcher().add_site(root)
    crawler.SiteWatcher().run_cycle()
    del web[root + '/a']
    crawler.SiteWatcher().run_cycle()
    crawler.SiteWatcher().run_cycle()
    assert [(p['event'], p['page_url']) for p in posts] == [('gone', root + '/a')]


def test_dead_links_the_site_dropped_are_forgotten(web):
    root = 'https://tidy.example'
    web[root] = (200, _html('Home') + '<a href="/dead">a</a><a href="/was">b</a>')
    web[root + '/was'] = (200, _html('Was here'))
    crawler.SiteWatcher().add_site(root)
    crawler.SiteWatcher().run_cycle()
    web[root] = (200, _html('Home'))
    del web[root + '/was']
    crawler.SiteWatcher().run_cycle()
    # /was has history, so it stays.
    assert dict(_all('SELECT url, status FROM Pages')) == {root: 'archived', root + '/was': 'gone (404)'}


def test_a_slow_site_gives_way_and_goes_on_next_time(web, monkeypatch):
    """One site with a long Crawl-delay kept every other site waiting for days."""
    root = 'https://slow.example'
    web[root] = (200, _html('Home') + ''.join('<a href="/%d">x</a>' % i for i in range(6)))
    for i in range(6):
        web['%s/%d' % (root, i)] = (200, _html('Page %d' % i))
    crawler.SiteWatcher().add_site(root)
    clock = [0.0]

    def tick():
        clock[0] += 600
        return clock[0]

    monkeypatch.setattr(crawler.time, 'monotonic', tick)
    crawler.SiteWatcher().run_cycle()
    first = len(_all('SELECT * FROM PageVersions'))
    assert 0 < first < 7
    for _ in range(3):
        crawler.SiteWatcher().run_cycle()
    assert len(_all('SELECT * FROM PageVersions')) == 7


def test_only_one_crawl_at_a_time(web, monkeypatch, capsys):
    root = 'https://lock.example'
    web[root] = (200, _html('Home'))
    crawler.SiteWatcher().add_site(root)
    with crawler.crawl_lock() as mine:
        assert mine
        _cli(monkeypatch, 'run', '--once')
        assert 'Another crawl is still running' in capsys.readouterr().out
        assert _all('SELECT * FROM PageVersions') == []
    _cli(monkeypatch, 'run', '--once')
    assert len(_all('SELECT * FROM PageVersions')) == 1


def test_the_homepage_is_fetched_once_per_crawl(web, monkeypatch):
    root = 'https://once.example'
    web[root] = (200, _html('Home'))
    crawler.SiteWatcher().add_site(root)
    seen = []
    real = crawler.http_get
    monkeypatch.setattr(crawler, 'http_get', lambda url, **k: seen.append(url) or real(url, **k))
    crawler.SiteWatcher().run_cycle()
    assert seen == [root] and len(_all('SELECT * FROM PageVersions')) == 1


def test_only_the_selected_part_is_watched(web, monkeypatch):
    page = 'https://box.example/lamp'
    html = '<html><body><p>Ad %s</p><div id="price">$%s</div></body></html>'
    web[page] = (200, html % ('one', 40))
    _cli(monkeypatch, 'add-site', page, '--only-page', '--selector', '#price')
    crawler.SiteWatcher().run_cycle()
    web[page] = (200, html % ('two', 40))
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT content_text FROM PageVersions') == [('$40',)]
    web[page] = (200, html % ('two', 35))
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT added_text, removed_text FROM Changes') == [('$35', '$40')]
    web[page] = (200, '<p>Redesigned</p>')
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT status FROM Pages') == [('no text in the watched part',)]
    with pytest.raises(SystemExit):
        _cli(monkeypatch, 'add-site', 'https://box.example/x', '--selector', 'div[')
    assert len(_all('SELECT id FROM Sites')) == 1


def test_adding_the_www_name_later_does_not_store_pages_twice(web):
    for root in ('https://twice.example', 'https://www.twice.example'):
        web[root] = web[root + '/'] = (200, _html('Home') + '<a href="/a">a</a>')
        web[root + '/a'] = (200, _html('Page a'))
        crawler.SiteWatcher().add_site(root)
    crawler.SiteWatcher().run_cycle()
    assert len(_all('SELECT * FROM Sites')) == 1
    assert len(_all('SELECT * FROM Pages')) == 2


def test_a_homepage_listed_with_a_slash_is_fetched_once(web, monkeypatch):
    root = 'https://slash.example'
    web[root] = web[root + '/'] = (200, _html('Home'))
    monkeypatch.setattr(crawler, 'parse_sitemap_urls', lambda r, *_: [r + '/'])
    site_id = db.add_site(root, root)
    db.upsert_page(site_id, root + '/', root + '/')
    seen = []
    real = crawler.http_get
    monkeypatch.setattr(crawler, 'http_get', lambda url, **k: seen.append(url) or real(url, **k))
    crawler.SiteWatcher().run_cycle()
    assert len(seen) == 1 and len(_all('SELECT * FROM PageVersions')) == 1


def test_a_webhook_that_was_down_gets_every_event_later(web, monkeypatch):
    up, posts = [False], []

    class Answer:
        status_code = 200
        close = staticmethod(lambda: None)

    def post(url, json, timeout, stream):
        if not up[0]:
            raise OSError('connection refused')
        posts.append((json['event'], json['page_url']))
        return Answer()

    monkeypatch.setattr(crawler.requests, 'post', post)
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hooks.test/x')
    root = 'https://hook.example'
    web[root] = (200, _html('Home') + '<a href="/a">a</a>')
    web[root + '/a'] = (200, _html('One'))
    crawler.SiteWatcher().add_site(root)
    crawler.SiteWatcher().run_cycle()
    web[root + '/a'] = (200, _html('Two'))
    crawler.SiteWatcher().run_cycle()
    del web[root + '/a']
    crawler.SiteWatcher().run_cycle()
    assert posts == [] and len(db.queued_webhooks()) == 2
    up[0] = True
    crawler.SiteWatcher().run_cycle()
    assert posts == [('changed', root + '/a'), ('gone', root + '/a')] and db.queued_webhooks() == []


def test_changes_are_shown_after_a_run_and_by_command(web, monkeypatch, capsys):
    root = 'https://seen.example'
    web[root] = (200, _html('Bread $4'))
    crawler.SiteWatcher().add_site(root)
    _cli(monkeypatch, 'changes')
    assert 'no changes yet' in capsys.readouterr().out
    _cli(monkeypatch, 'run', '--once')
    assert 'change' not in capsys.readouterr().out
    web[root] = (200, _html('Bread $6'))
    _cli(monkeypatch, 'run', '--once')
    assert '1 change, `changes` shows them:\n  ' + root in capsys.readouterr().out
    _cli(monkeypatch, 'changes', '--site', '1')
    out = capsys.readouterr().out
    assert root in out and '  - Bread $4\n  + Bread $6' in out
    crawler.SiteWatcher().add_site('https://quiet.example')
    _cli(monkeypatch, 'changes', '--site', '2')
    assert 'no changes yet' in capsys.readouterr().out


def test_a_pdf_alone_is_not_a_good_crawl(web, monkeypatch):
    monkeypatch.setattr(crawler, 'http_get', lambda url, **k: (200, {'content-type': 'application/pdf'}, ''))
    crawler.SiteWatcher().add_site('https://pdf.example/menu.pdf', only_page=True)
    crawler.SiteWatcher().run_cycle()
    assert _all('SELECT status, last_crawled FROM Sites') == [('error', None)]
    assert _all('SELECT status FROM Pages') == [('not a web page',)]


def test_adding_a_selector_to_a_watched_site_forgets_old_etags(web):
    sw = crawler.SiteWatcher()
    site_id = sw.add_site('https://again.example/a', only_page=True)
    page_id, = _all('SELECT id FROM Pages')[0]
    db.mark_page_archived(page_id, '2026-01-01T00:00:00', ('"v1"', None))
    assert sw.add_site('https://again.example/a', only_page=True, css_selector='#x') == site_id
    assert _all('SELECT etag FROM Pages') == [(None,)]


def _sites_crawl(url):
    crawler.SiteWatcher().add_site(url)
    crawler.SiteWatcher().run_cycle()


def test_a_broken_image_address_does_not_stop_the_site(web):
    root = 'https://img.example'
    web[root] = (200, _html('Home') + '<img src="http://[x"><img src="/ok.png"><a href="/a">a</a>')
    web[root + '/a'] = (200, _html('Page a'))
    _sites_crawl(root)
    assert _all('SELECT status FROM Sites') == [('ok',)]
    assert sorted(_all('SELECT content_text FROM PageVersions')) == [('Home\na',), ('Page a',)]
    assert ('["%s/ok.png"]' % root,) in _all('SELECT image_urls FROM PageVersions')


def test_a_page_that_breaks_the_crawl_does_not_come_first_again(web, monkeypatch):
    root = 'https://boom.example'
    web[root] = (200, _html('Home') + '<a href="/bad">bad</a>')
    web[root + '/bad'] = (200, _html('Bad'))
    real = utils.extract_image_urls

    def boom(html, url, selector=None):
        if url.endswith('/bad'):
            raise RuntimeError('unexpected')
        return real(html, url, selector)
    monkeypatch.setattr(utils, 'extract_image_urls', boom)
    sw = crawler.SiteWatcher()
    sw.add_site(root)
    conn = db.get_conn()
    conn.execute("UPDATE Pages SET last_checked='2026-01-01' WHERE url=?", (root,))  # so /bad goes first
    conn.commit()
    conn.close()
    sw.run_cycle()
    assert _all('SELECT status FROM Pages WHERE url=?', root + '/bad') == [('failed (error, see the log)',)]
    sw.run_cycle()
    assert _all('SELECT content_text FROM PageVersions') == [('Home\nbad',)]


def test_a_site_removed_during_its_crawl_leaves_nothing_in_the_next_one(web, monkeypatch):
    """Ids are used again: the rest of the old site's pages went into the new site."""
    root = 'https://old.example'
    web[root] = (200, _html('Old home') + '<a href="/a">a</a>')
    web[root + '/a'] = (200, _html('Old a'))
    web['https://new.example/x'] = (200, _html('New'))
    sw = crawler.SiteWatcher()
    old = sw.add_site(root)
    get = crawler.http_get

    def swap(url, **k):
        if url == root + '/a' and _all("SELECT 1 FROM Sites WHERE root_url LIKE '%old%'"):
            db.remove_site(old)
            assert sw.add_site('https://new.example/x', only_page=True) == old
        return get(url, **k)
    monkeypatch.setattr(crawler, 'http_get', swap)
    sw.run_cycle()
    assert _all("SELECT url FROM Pages") == [('https://new.example/x',)]
    assert _all("SELECT 1 FROM PageVersions WHERE content_text LIKE 'Old%'") == []


def test_settings_saved_during_the_fetch_are_not_hidden_by_an_etag(web, monkeypatch):
    url = 'https://race.example/a'
    sw = crawler.SiteWatcher()
    site_id = sw.add_site(url, only_page=True)

    def get(u, **k):
        app.test_client().post('/site/%d/edit' % site_id, data={'active': 'on', 'css_selector': '#p'})
        return 200, {'content-type': 'text/html', 'etag': '"v1"'}, '<p id="p">Price</p><p>Rest</p>'
    monkeypatch.setattr(crawler, 'http_get', get)
    sw.run_cycle()
    assert _all('SELECT etag FROM Pages') == [(None,)]
    sw.run_cycle()
    assert _all('SELECT content_text FROM PageVersions ORDER BY id DESC LIMIT 1') == [('Price',)]
    assert _all('SELECT etag FROM Pages') == [('"v1"',)]


def test_a_page_is_reported_gone_once_through_an_outage(web, monkeypatch):
    url = 'https://flap.example/a'
    sent = []
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append(c['event']))
    web[url] = (200, _html('Here'))
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    for status in (200, 404, 500, 404, 0, 404):
        web[url] = (status, _html('Here') if status == 200 else '')
        sw.run_cycle()
    assert sent == ['gone']
    web[url] = (200, _html('Here'))
    sw.run_cycle()
    assert _all('SELECT status FROM Pages') == [('archived',)]


def test_a_refused_webhook_body_does_not_hold_up_the_others(web, monkeypatch):
    class Answer:
        close = staticmethod(lambda: None)

        def __init__(self, code):
            self.status_code = code
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'https://hook.example/x')
    monkeypatch.setattr(crawler, '_webhook_down', False)
    codes, sent = {'/bad': 400, '/later': 500}, []

    def post(url, json, timeout, stream):
        sent.append(json['page_url'])
        return Answer(codes.get(json['page_url'], 200))
    monkeypatch.setattr(crawler.requests, 'post', post)
    for page in ('/bad', '/later', '/good'):
        db.queue_webhook({'page_url': page})
    crawler.send_queued_webhooks()
    assert sent == ['/bad', '/later', '/good']
    assert [b for b, in _all('SELECT body FROM WebhookQueue')] == ['{"page_url": "/later"}']


def test_links_start_from_the_redirected_or_base_address(web, monkeypatch):
    root = 'https://home.example'
    monkeypatch.setattr(crawler, 'http_get', lambda url, **k: (
        200, {'content-type': 'text/html', 'x-final-url': root + '/en/'}, _html('Hi') + '<a href="about">a</a>'))
    crawler.SiteWatcher().add_site(root)
    assert {u for u, in _all('SELECT url FROM Pages')} == {root, root + '/en/about'}
    html = '<base href="/shop/"><a href="cart">c</a><img src="i.png">'
    assert crawler.extract_internal_links(html, root, 'home.example') == [root + '/shop/cart']
    assert utils.extract_image_urls(html, root) == [root + '/shop/i.png']


def test_a_clock_set_back_does_not_lengthen_the_wait(monkeypatch):
    waits = []
    monkeypatch.setattr(crawler.time, 'sleep', waits.append)
    sw = crawler.SiteWatcher()
    sw._last_request_time[1] = crawler.time.time() + 3600
    sw._maybe_sleep(1, 2)
    assert waits == [2]


def test_http_and_https_links_are_one_page(web):
    root = 'http://both.example'
    web[root] = (200, _html('Home') + '<a href="https://both.example/">home</a><a href="https://both.example/a">a</a><a href="/a">a</a>')
    crawler.SiteWatcher().add_site(root)
    assert len(_all('SELECT url FROM Pages')) == 2


def test_a_webhook_that_redirects_keeps_the_change(web, monkeypatch):
    class Answer:
        status_code, url = 200, 'https://hook.example/x/'
        close = staticmethod(lambda: None)

        class First:
            status_code = 301
        history = [First]

        class request:
            method = 'GET'
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'https://hook.example/x')
    monkeypatch.setattr(crawler.requests, 'post', lambda *a, **k: Answer)
    crawler.notify_change({'page_url': '/a'})
    assert len(_all('SELECT * FROM WebhookQueue')) == 1
    Answer.First.status_code = 302  # the same path, so still a move
    crawler.send_queued_webhooks()
    assert len(_all('SELECT * FROM WebhookQueue')) == 1
    Answer.url = 'https://hook.example/thanks'  # taken, and answered with a page
    crawler.send_queued_webhooks()
    assert _all('SELECT * FROM WebhookQueue') == []
    crawler._webhook_down = True
    crawler.notify_change({'page_url': '/b'})
    Answer.url, Answer.request.method = 'https://hook.example/x/', 'POST'  # a 307 or 308 repeats it
    crawler.send_queued_webhooks()
    assert _all('SELECT * FROM WebhookQueue') == []


def test_a_webhook_out_of_order_is_left_alone_for_the_cycle(web, monkeypatch):
    calls = []

    def post(url, json, timeout, stream):
        calls.append(json)
        raise OSError('timeout')
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'https://hook.example/x')
    monkeypatch.setattr(crawler.requests, 'post', post)
    for n in range(3):
        crawler.notify_change({'page_url': '/a', 'new_version_id': n})
    assert len(calls) == 1 and len(_all('SELECT * FROM WebhookQueue')) == 3

    class Broken:
        status_code = 500
        close = staticmethod(lambda: None)
    monkeypatch.setattr(crawler.requests, 'post', lambda *a, **k: calls.append(1) or Broken)
    for _ in range(20):
        db.queue_webhook({'page_url': '/b'})
    crawler.send_queued_webhooks()
    assert len(calls) == 1 + crawler.MAX_WEBHOOK_FAILURES


def test_a_page_that_redirects_to_another_watched_page_is_gone(web, monkeypatch):
    """A deleted post "changed" into the homepage and copied its every later edit."""
    root, sent = 'https://moved.example', []
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append((c['event'], c['page_url'])))
    web[root] = (200, _html('Home') + '<a href="/post">p</a><a href="/me">m</a>')
    web[root + '/post'], web[root + '/me'] = (200, _html('Post')), (200, _html('Me'))
    _sites_crawl(root)
    web[root + '/post'] = (200, web[root][1], root + '/')
    web[root + '/me'] = (200, _html('Sign in'), root + '/login?next=/me')
    sw = crawler.SiteWatcher()
    sw.run_cycle()
    sw.run_cycle()
    assert sorted(sent) == [('gone', root + '/me'), ('gone', root + '/post')]
    assert _all('SELECT * FROM Changes') == []
    assert _all('SELECT status FROM Pages WHERE url=?', root + '/post') == [('redirects to %s/' % root,)]
    web[root + '/post'] = (200, _html('Post is back'))
    sw.run_cycle()
    assert sent[-1] == ('changed', root + '/post')


def test_a_redirect_to_the_same_page_or_an_unwatched_one_is_followed(web):
    web['https://slash.example'] = (200, _html('Home') + '<a href="/a">a</a><a href="/latest">l</a>')
    web['https://slash.example/a'] = (200, _html('Page a'), 'https://www.slash.example/a/')
    web['https://slash.example/latest'] = (200, _html('Version 4'), 'https://slash.example/v4')
    _sites_crawl('https://slash.example')
    assert {t for t, in _all('SELECT content_text FROM PageVersions')} == {'Home\na l', 'Page a', 'Version 4'}


def test_a_new_selector_or_text_mode_is_not_reported_as_a_change(web, monkeypatch, capsys):
    url = 'https://lamp.example/a'
    page = '<p id="price">$12</p><p id="stock">4 left</p>'
    web[url] = (200, page)
    _cli(monkeypatch, 'add-site', url, '--only-page', '--selector', '#price')
    sw = crawler.SiteWatcher()
    sw.run_cycle()
    capsys.readouterr()
    _cli(monkeypatch, 'add-site', url, '--only-page', '--selector', '#stock')
    assert 'use "#price, #stock"' in capsys.readouterr().out
    sw.run_cycle()
    app.test_client().post('/site/1/edit', data={'active': 'on', 'css_selector': ''})
    sw.run_cycle()
    assert [t for t, in _all('SELECT content_text FROM PageVersions')] == ['$12', '4 left', '$12\n4 left']
    assert _all('SELECT * FROM Changes') == []
    web[url] = (200, page.replace('12', '99'))
    sw.run_cycle()
    assert _all('SELECT added_text FROM Changes') == [('$99',)]


def test_adding_a_site_again_keeps_its_settings_and_says_what_matters(web, monkeypatch, capsys):
    url = 'https://again2.example'
    _cli(monkeypatch, 'add-site', url)
    assert 'homepage could not be read now (answer 404)' in capsys.readouterr().out
    app.test_client().post('/site/1/edit', data={'crawl_delay': '30'})
    _cli(monkeypatch, 'add-site', url)
    assert 'turned off' in capsys.readouterr().out
    assert _all('SELECT crawl_delay, active FROM Sites') == [(30, 0)]


def test_run_says_what_could_not_be_read(web, monkeypatch, capsys):
    _cli(monkeypatch, 'add-site', 'https://down.example/a', '--only-page')
    capsys.readouterr()
    _cli(monkeypatch, 'run', '--once')
    out = capsys.readouterr().out
    assert 'https://down.example/a: error' in out and '1 gone (404)' in out


def test_only_the_version_number_of_a_picture_changed(web):
    url = 'https://pic.example/a'
    web[url] = (200, _html('One') + '<img src="/a.png?v=1"><img src="/img?id=1">')
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    web[url] = (200, _html('Two') + '<img src="/a.png?v=2"><img src="/img?id=2">')
    sw.run_cycle()
    assert _all('SELECT new_image_urls FROM Changes') == [('["https://pic.example/img?id=2"]',)]


def test_homepage_that_moved_to_another_domain_still_gives_its_links(web):
    web['https://oldname.example'] = (200, _html('Hi') + '<a href="/a">a</a>', 'https://newname.example/')
    crawler.SiteWatcher().add_site('https://oldname.example')
    assert ('https://oldname.example/a',) in _all('SELECT url FROM Pages')


def test_a_failed_crawl_after_new_settings_does_not_invent_a_change(web):
    url = 'https://typo.example/a'
    page = '<p id="price">$12</p><p>Lamp</p>'
    web[url] = (200, page)
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    client = app.test_client()
    client.post('/site/1/edit', data={'active': 'on', 'css_selector': '#prise'})
    sw.run_cycle()                      # matches nothing
    client.post('/site/1/edit', data={'active': 'on', 'css_selector': '#price'})
    for answer in ((503, ''), (404, ''), (200, page)):
        web[url] = answer
        sw.run_cycle()
    assert [t for t, in _all('SELECT content_text FROM PageVersions')] == ['$12\nLamp', '$12']
    assert _all('SELECT * FROM Changes') == []


def test_settings_with_the_same_text_do_not_hide_the_next_change(web):
    url = 'https://same.example/a'
    web[url] = (200, '<p id="x">Old</p>')
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    app.test_client().post('/site/1/edit', data={'active': 'on', 'css_selector': '#x'})
    sw.run_cycle()
    web[url] = (200, '<p id="x">New</p>')
    sw.run_cycle()
    assert _all('SELECT removed_text, added_text FROM Changes') == [('Old', 'New')]


def test_versions_from_before_settings_were_kept(web):
    """read_as is NULL on them: a change is a change, unless the settings are edited."""
    url = 'https://before.example/a'
    web[url] = (200, '<p id="x">One</p><p>Rest</p>')
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    conn = db.get_conn()
    conn.execute('UPDATE PageVersions SET read_as=NULL')
    conn.commit()
    conn.close()
    app.test_client().post('/site/1/edit', data={'active': 'on', 'css_selector': '#x'})
    sw.run_cycle()
    assert _all('SELECT * FROM Changes') == []


def test_a_redirect_whose_target_fails_for_once(web, monkeypatch):
    root, sent = 'https://flaky.example', []
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append(c['event']))
    web[root] = (200, _html('Home') + '<a href="/post">p</a><a href="/new">n</a><a href="/?p=12">q</a>')
    web[root + '/post'], web[root + '/new'], web[root + '/?p=12'] = (200, _html('Post')), (200, _html('New')), (200, _html('Plain'))
    _sites_crawl(root)
    web[root + '/post'] = (200, _html('New'), root + '/new')
    web[root + '/?p=12'] = (200, web[root][1], root + '/')
    sw = crawler.SiteWatcher()
    for status in (200, 503, 200, 200):
        web[root + '/new'] = (status, _html('New'))
        sw.run_cycle()
    assert sent == ['gone', 'gone']
    assert _all('SELECT * FROM Changes') == []


def test_not_modified_after_a_redirect_is_gone_too(web, monkeypatch):
    root = 'https://notmod.example'
    web[root] = (200, _html('Home') + '<a href="/post">p</a>')
    web[root + '/post'] = (200, _html('Post'))
    _sites_crawl(root)
    get = crawler.http_get
    monkeypatch.setattr(crawler, 'http_get', lambda url, **k: (304, {'x-final-url': root + '/'}, '') if url.endswith('/post') else get(url, **k))
    crawler.SiteWatcher().run_cycle()
    assert _all("SELECT status FROM Pages WHERE url LIKE '%post'") == [('redirects to %s/' % root,)]


@pytest.mark.parametrize('path, login', [
    ('/login', True), ('/wp-login.php', True), ('/users/sign_in', True), ('/en/sign-up/', True), ('/login?next=/a', True),
    ('/login-tips', False), ('/signing', False), ('/blog/in', False)])
def test_login_addresses(path, login):
    from urllib.parse import urlparse
    assert bool(crawler.LOGIN_PATH.search(urlparse(path).path)) is login


@pytest.mark.parametrize('known', [True, False])
def test_a_page_that_always_redirected_is_followed(web, monkeypatch, known):
    """/latest leads to each new issue; the homepage links the issue from then on."""
    root, sent = 'https://mag.example', []
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append((c['event'], c['page_url'])))
    web[root] = (200, _html('Home') + '<a href="/latest">l</a>')
    web[root + '/latest'] = (200, _html('Issue 1'), root + '/issue/1')
    _sites_crawl(root)
    if not known:  # stored before read_from was
        conn = db.get_conn()
        conn.execute('UPDATE PageVersions SET read_from=NULL')
        conn.commit()
        conn.close()
    for n in (2, 3):
        web[root] = (200, _html('Home') + '<a href="/latest">l</a><a href="/issue/%d"></a>' % n)
        web[root + '/latest'] = (200, _html('Issue %d' % n), root + '/issue/%d' % n)
        web[root + '/issue/%d' % n] = (200, _html('Issue %d' % n))
        crawler.SiteWatcher().run_cycle()
    assert sent == [('changed', root + '/latest')] * 2


def test_a_broken_archivebox_is_given_up_for_the_site(web, monkeypatch):
    root, asked = 'https://ab.example', []
    web[root] = (200, _html('Home') + ''.join('<a href="/%d">x</a>' % i for i in range(5)))
    for i in range(5):
        web['%s/%d' % (root, i)] = (200, _html('Page %d' % i))
    monkeypatch.setattr(crawler, 'archivebox_available', lambda: True)
    monkeypatch.setattr(crawler, 'archive_url', lambda url: asked.append(url) or {})
    _sites_crawl(root)
    assert len(asked) == 2 and len(_all('SELECT * FROM PageVersions')) == 6


def test_a_locked_database_does_not_end_the_cycle(web, monkeypatch):
    sw = crawler.SiteWatcher()
    for name in ('one', 'two'):
        web['https://%s.example/a' % name] = (200, _html(name))
        sw.add_site('https://%s.example/a' % name, only_page=True)
    crawl, set_status = sw.crawl_site, db.set_page_status

    def locked(*a):
        raise sqlite3.OperationalError('database is locked')

    def crawl_site(site):
        if site['id'] == 1:
            sw._current_page = 1
            monkeypatch.setattr(db, 'set_page_status', locked)
            locked()
        monkeypatch.setattr(db, 'set_page_status', set_status)
        return crawl(site)
    monkeypatch.setattr(sw, 'crawl_site', crawl_site)
    sw.run_cycle()
    assert _all('SELECT content_text FROM PageVersions') == [('two',)]


def test_health_fails_when_the_database_is_gone(web, monkeypatch, tmp_path):
    assert app.test_client().get('/health').status_code == 200
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'gone.db')
    assert app.test_client().get('/health').status_code == 500


def test_with_archivebox_the_live_page_is_read(web, monkeypatch):
    """A 404 page came back as a snapshot like any other, so the page had "changed"."""
    root, sent, asked = 'https://snap.example', [], []
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append((c['event'], c['page_url'])))
    monkeypatch.setattr(crawler, 'archivebox_available', lambda: True)
    monkeypatch.setattr(crawler, 'archive_url', lambda url: asked.append(url) or {'raw_output': 'ok'})
    monkeypatch.setattr(crawler, 'get_archived_html', lambda url: (web[url][1], {'url': url}), raising=False)  # how it was
    web[root] = (200, _html('Home') + '<a href="/offer">o</a>')
    web[root + '/offer'] = (200, _html('Offer'))
    _sites_crawl(root)
    web[root + '/offer'] = (404, _html('Not found'))
    crawler.SiteWatcher().run_cycle()
    assert sent == [('gone', root + '/offer')] and set(asked) == {root, root + '/offer'}


def test_archivebox_is_not_given_a_password(web, monkeypatch):
    monkeypatch.setattr(crawler, 'archivebox_available', lambda: True)
    monkeypatch.setattr(crawler, 'archive_url', lambda url: pytest.fail('asked for ' + url))
    web['https://u:p@snap.example/a'] = (200, _html('A'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://u:p@snap.example/a', only_page=True)
    sw.run_cycle()
    assert _all('SELECT content_text FROM PageVersions') == [('A',)]


def test_a_pattern_taken_out_after_the_selector_changed_is_no_change(web, monkeypatch):
    """Only the pattern made the two readings equal. The old text stayed, marked as read
    the new way, and without the pattern its footer had been "removed"."""
    url, sent = 'https://mode.example/a', []
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append(c['event']))
    page = '<main><p>Price 5</p>%s</main><footer>17 views today</footer>'
    web[url] = (200, page % '')
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    for column, value in (('ignore_patterns', r'\d+ views today'), ('css_selector', 'main'), ('ignore_patterns', '')):
        with db.writing() as conn:
            conn.execute('UPDATE Sites SET %s=?' % column, (value,))
        sw.run_cycle()
    assert sent == [] and _all('SELECT content_text FROM PageVersions ORDER BY id DESC LIMIT 1') == [('Price 5',)]
    web[url] = (200, page % '<p>New</p>')
    sw.run_cycle()
    assert sent == ['changed']


def test_pictures_only_a_browser_shows_are_not_new_at_the_next_edit(web):
    url = 'https://lazy.example/a'
    web[url] = (200, _html('Price 5'))
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    with db.writing() as conn:
        conn.execute("UPDATE Sites SET css_selector='body'")  # any new way of reading
    web[url] = (200, _html('Price 5<img src="/1.png">'))
    sw.run_cycle()
    web[url] = (200, _html('Price 6<img src="/1.png">'))
    sw.run_cycle()
    assert [json.loads(i or '[]') for i, in _all('SELECT new_image_urls FROM Changes')] == [[]]


@pytest.mark.parametrize('login', ['', 'u:p@'])
def test_www_links_use_the_rules_of_the_site(web, monkeypatch, login):
    """While robots.txt could not be read, a site with a login did not read them."""
    root, prices = 'https://%srules.example' % login, 'https://%swww.rules.example/prices' % login
    monkeypatch.setattr(crawler, 'fetch_robots', lambda *a: None)
    web[root] = (200, _html('Home') + '<a href="https://www.rules.example/prices">p</a>')
    web[prices] = (200, _html('Lamp 5'))
    _sites_crawl(root)
    assert dict(_all('SELECT url, status FROM Pages')) == {root: 'archived', prices: 'archived'}


def test_an_old_question_does_not_delete_another_site(web, monkeypatch):
    sw = crawler.SiteWatcher()
    first = sw.add_site('https://first.example/a', only_page=True)

    def answer(question):  # meanwhile, in another terminal
        db.remove_site(first)
        assert sw.add_site('https://second.example/b', only_page=True) == first
        return 'y'
    monkeypatch.setattr('builtins.input', answer)
    with pytest.raises(SystemExit, match='nothing deleted'):
        _cli(monkeypatch, 'remove-site', str(first))
    assert _all('SELECT root_url FROM Sites') == [('https://second.example/b',)]


def test_search_in_a_long_price_list_does_not_take_minutes(web):
    web['https://list.example/a'] = (200, '<br>'.join('Screw M%d in stock 1.01 euro' % i for i in range(16000)))
    sw = crawler.SiteWatcher()
    sw.add_site('https://list.example/a', only_page=True)
    sw.run_cycle()
    started = time.monotonic()
    hits = db.search_page_versions('stock AND euro')
    assert time.monotonic() - started < 2
    assert '<b>stock</b>' in hits[0]['snippet'] and len(hits[0]['snippet']) < 300


def test_many_new_pages_do_not_keep_a_known_one_from_its_turn(web, monkeypatch):
    base = 'https://news.example'
    web[base] = (200, 'Home')
    web[base + '/prices'] = (200, 'Price 5')
    listed = [base + '/prices']
    monkeypatch.setattr(crawler, 'parse_sitemap_urls', lambda *a: list(listed))
    sw = crawler.SiteWatcher()
    sw.add_site(base)
    sw.run_cycle()
    # From now on more new stories than one crawl has time for, each time.
    monkeypatch.setattr(crawler, 'MAX_SITE_SECONDS', -1)
    web[base + '/prices'] = (200, 'Price 6')
    for day in range(4):
        for n in range(5):
            web['%s/story-%s-%s' % (base, day, n)] = (200, 'Story')
            listed.append('%s/story-%s-%s' % (base, day, n))
        sw.run_cycle()
    assert _all('SELECT added_text FROM Changes') == [('Price 6',)]


def test_the_homepage_is_compared_in_every_crawl_of_a_big_site(web, monkeypatch):
    base = 'https://ticker.example'
    pages = [base + '/story-%s' % n for n in range(6)]
    web.update({url: (200, 'Story') for url in pages})
    web[base] = (200, 'News 0')
    monkeypatch.setattr(crawler, 'parse_sitemap_urls', lambda *a: pages)
    sw = crawler.SiteWatcher()
    sw.add_site(base)
    sw.run_cycle()
    monkeypatch.setattr(crawler, 'MAX_SITE_SECONDS', -1)  # time for one page
    for n in (1, 2, 3):
        web[base] = (200, 'News %s' % n)
        sw.run_cycle()
    assert _all('SELECT added_text FROM Changes ORDER BY id') == [('News 1',), ('News 2',), ('News 3',)]


def test_run_names_a_change_when_a_site_is_removed_meanwhile(web, monkeypatch, capsys):
    kept, other = 'https://kept.example/a', 'https://other.example/b'
    web[kept] = web[other] = (200, 'Price 5')
    sw = crawler.SiteWatcher()
    sw.add_site(kept, only_page=True)
    second = sw.add_site(other, only_page=True)
    sw.run_cycle()
    web[other] = (200, 'Price 6')
    sw.run_cycle()
    web[kept] = (200, 'Price 7')
    cycle = crawler.SiteWatcher.run_cycle
    monkeypatch.setattr(crawler.SiteWatcher, 'run_cycle', lambda self: db.remove_site(second) and cycle(self))
    capsys.readouterr()
    _cli(monkeypatch, 'run', '--once')
    assert '1 change,' in capsys.readouterr().out
    # And not again in the next crawl, whatever the clock said in this one.
    conn = db.get_conn()
    conn.execute("UPDATE Changes SET detected_at='2099-01-01T00:00:00'")
    conn.commit()
    conn.close()
    _cli(monkeypatch, 'run', '--once')
    assert 'change' not in capsys.readouterr().out


def test_a_refused_webhook_stays_when_a_site_is_removed_meanwhile(web, monkeypatch):
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hook.example')
    site = crawler.SiteWatcher().add_site('https://b.example/b', only_page=True)
    for event in ({'n': 'A1'}, {'n': 'A2'}, {'n': 'B', 'site_id': site}):
        db.queue_webhook(event)

    def post(event, **kw):
        if event['n'] == 'A1':
            db.remove_site(site)
            return False
        return True
    monkeypatch.setattr(crawler, '_post_webhook', post)
    crawler.send_queued_webhooks()
    assert [json.loads(r['body'])['n'] for r in db.queued_webhooks()] == ['A1']


@pytest.fixture
def receiver(web, monkeypatch):
    """A real webhook receiver at /hook; answer(handler, event) decides what it says.
    web for an empty database of its own."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            event = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            box.answer(self, event)

        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    class box:
        got = []

        @staticmethod
        def redirect(handler, code, to):
            handler.send_response(code)
            handler.send_header('Location', to)
            handler.end_headers()
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    box.port = server.server_port
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://me:S3cret@127.0.0.1:%s/hook' % box.port)
    yield box
    server.shutdown()
    server.server_close()


def test_a_receiver_that_hangs_up_on_one_event_gets_the_others(receiver):
    def answer(handler, event):
        if event['n'] == 1:
            return  # no answer at all, as after a crash in its code
        receiver.got.append(event['n'])
        handler.send_response(200)
        handler.end_headers()
    receiver.answer = answer
    for n in (1, 2, 3):
        db.queue_webhook({'n': n, 'page_url': 'x'})
    crawler.send_queued_webhooks()
    assert receiver.got == [2, 3]
    assert [json.loads(r['body'])['n'] for r in db.queued_webhooks()] == [1]


@pytest.mark.parametrize('code', [302, 303])
@pytest.mark.parametrize('to', ['/hook?receipt=1', '/hook'])
def test_a_receiver_that_answers_with_its_receipt_page_has_taken_the_event(receiver, code, to):
    def answer(handler, event):
        receiver.got.append(event['n'])
        receiver.redirect(handler, code, to)
    receiver.answer = answer
    for n in (1, 2):
        db.queue_webhook({'n': n, 'page_url': 'x'})
    crawler.send_queued_webhooks()
    crawler.send_queued_webhooks()
    assert receiver.got == [1, 2] and db.queued_webhooks() == []


@pytest.mark.parametrize('code, to', [(301, '/hook/'), (302, '/hook/?token=a%7Cb'), (302, '/login?rd=x')])
def test_an_event_that_a_redirect_swallowed_waits_and_no_password_is_logged(receiver, caplog, code, to):
    receiver.answer = lambda handler, event: receiver.redirect(handler, code, 'http://me:S3cret@127.0.0.1:%s%s' % (receiver.port, to))
    db.queue_webhook({'n': 1, 'page_url': 'x'})
    crawler.send_queued_webhooks()
    assert len(db.queued_webhooks()) == 1
    assert 'redirects to' in caplog.text and 'S3cret' not in caplog.text


def test_a_broken_header_in_the_answer_puts_no_token_in_the_log(receiver, monkeypatch, caplog):
    def answer(handler, event):
        handler.wfile.write(b'HTTP/1.0 200 OK\r\nno header\r\nX-A: b\r\n\r\n')
    receiver.answer = answer
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://127.0.0.1:%s/hook?token=S3cret' % receiver.port)
    db.queue_webhook({'n': 1, 'page_url': 'x'})
    crawler.send_queued_webhooks()
    assert db.queued_webhooks() == [] and 'S3cret' not in caplog.text


def test_an_event_waits_when_the_hook_moved_to_another_port(receiver):
    """A 302 there makes the POST a GET, which the new address may well answer with 200."""
    class Moved(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            receiver.redirect(self, 302, 'http://127.0.0.1:%s/hook' % receiver.port)

        def log_message(self, *args):
            pass
    server = http.server.HTTPServer(('127.0.0.1', 0), Moved)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ['WPS_WEBHOOK_URL'] = 'http://127.0.0.1:%s/hook?token=a' % server.server_port  # receiver puts it back
    db.queue_webhook({'n': 1, 'page_url': 'x'})
    crawler.send_queued_webhooks()
    server.shutdown()
    server.server_close()
    assert len(db.queued_webhooks()) == 1


def test_a_mistyped_webhook_address_does_not_end_the_crawl(web, monkeypatch, capsys):
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://[your-server]/hook')
    web['https://a.example/a'] = (200, 'Price 5')
    crawler.SiteWatcher().add_site('https://a.example/a', only_page=True)
    _cli(monkeypatch, 'run', '--once')
    web['https://a.example/a'] = (200, 'Price 6')
    _cli(monkeypatch, 'run', '--once')
    assert '1 change,' in capsys.readouterr().out and len(db.queued_webhooks()) == 1


def test_output_cut_short_by_head_is_no_error(web):
    web['https://long.example/a'] = (200, 'Price 5')
    sw = crawler.SiteWatcher()
    sw.add_site('https://long.example/a', only_page=True)
    sw.run_cycle()
    web['https://long.example/a'] = (200, '<br>'.join('Line %d' % i for i in range(60000)))
    sw.run_cycle()
    out = subprocess.run('"%s" -m src.main changes | head -1; "%s" -m src.main status | true' % (sys.executable, sys.executable),
                         shell=True, capture_output=True, text=True, env={**os.environ, 'WPS_DB_PATH': str(db.DB_PATH)})
    assert 'https://long.example/a' in out.stdout and out.stderr == ''


@pytest.mark.parametrize('before, after', [('/about/', '/about'), ('/about', '/about/')])
@pytest.mark.parametrize('dead_link_stays', [False, True])
@pytest.mark.parametrize('redirects', [False, True])
def test_a_page_that_only_loses_or_gains_its_last_slash_is_not_lost(web, monkeypatch, before, after, dead_link_stays, redirects):
    base = 'https://rebuilt.example'
    events = []
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hook.example')
    monkeypatch.setattr(crawler, '_post_webhook', lambda event, **kw: 'about' in event['page_url'] and events.append(event['event']) or True)
    web[base] = (200, 'Home <a href="%s">About</a>' % before)
    web[base + before] = (200, 'Open 9 to 5')
    sw = crawler.SiteWatcher()
    sw.add_site(base)
    sw.run_cycle()
    del web[base + before]
    if redirects:
        web[base + before] = (200, 'Home', base)
    web[base] = (200, 'Home <a href="%s">About</a>' % after + ('<a href="%s">About</a>' % before if dead_link_stays else ''))
    web[base + after] = (200, 'Open 9 to 5')
    for _ in range(3):
        sw.run_cycle()
    web[base + after] = (200, 'Open 9 to 6')
    sw.run_cycle()
    assert _all("SELECT c.added_text, c.removed_text FROM Changes c JOIN PageVersions v ON v.id=c.page_version_new_id JOIN Pages p ON p.id=v.page_id"
                " WHERE p.url LIKE '%about%'") == [('Open 9 to 6', 'Open 9 to 5')]
    assert events == ['changed']
    assert ('archived',) == _all("SELECT status FROM Pages WHERE url LIKE '%about%'")[0]
    _cli(monkeypatch, 'verify')  # exits when one fails: the signed records hold the address stored first


def test_characters_nobody_sees_are_no_change_and_do_not_hide_a_word(web):
    url = 'https://shipping.example/a'
    web[url] = (200, '<p>Donau&shy;dampf&shy;schiff</p><p>Emoji \U0001f468\u200d\U0001f469</p><p>&#8203;</p>')
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    assert _all('SELECT content_text FROM PageVersions') == [('Donaudampfschiff\nEmoji \U0001f468\u200d\U0001f469',)]
    assert len(db.search_page_versions('Donaudampfschiff')) == 1
    # Stored with them by an older version.
    conn = db.get_conn()
    conn.execute("UPDATE PageVersions SET content_hash='x', content_text='Donau\u00addampf\u00adschiff\nEmoji \U0001f468\u200d\U0001f469'")
    conn.commit()
    conn.close()
    sw.run_cycle()
    assert _all('SELECT * FROM Changes') == []
    web[url] = (200, '<p>Donaudampf&shy;schiffe</p><p>Emoji \U0001f468\u200d\U0001f469</p>')
    sw.run_cycle()
    assert _all('SELECT added_text, removed_text FROM Changes') == [('Donaudampfschiffe', 'Donaudampfschiff')]


def test_a_misread_letter_that_ends_in_an_unseen_character_is_no_change(web):
    url = 'https://libros.example/a'
    web[url] = (200, _html('Guía rápida: 5 euros'))
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    conn = db.get_conn()
    conn.execute("UPDATE PageVersions SET read_as=NULL, read_from=NULL, content_hash='x', content_text=?",
                 ('Guía rápida: 5 euros'.encode().decode('latin-1'),))
    conn.commit()
    conn.close()
    sw.run_cycle()
    assert _all('SELECT * FROM Changes') == []


def test_a_page_read_at_its_other_spelling_is_not_gone_because_of_an_outage(web, monkeypatch):
    base = 'https://rebuilt.example'
    waits, listed = [], [base + '/about']
    monkeypatch.setattr(crawler, 'parse_sitemap_urls', lambda *a: list(listed))
    monkeypatch.setattr(crawler.SiteWatcher, '_maybe_sleep', lambda self, host, delay: waits.append(host))
    web[base] = (200, 'Home')
    web[base + '/about'] = (200, 'Open 9 to 5')
    sw = crawler.SiteWatcher()
    sw.add_site(base)
    sw.run_cycle()
    status = "SELECT status FROM Pages WHERE url LIKE '%about'"
    web[base + '/about/'] = web.pop(base + '/about')
    listed[:] = [base + '/about/']
    sw.run_cycle()
    listed.clear()  # the sitemap does not answer
    sw.run_cycle()
    assert _all(status) == [('archived',)]
    web[base + '/about/'] = (503, '')
    waits.clear()
    sw.run_cycle()
    assert _all(status) == [('failed (503)',)] and len(waits) == 3  # the homepage and both spellings
    del web[base + '/about/']
    sw.run_cycle()
    assert _all(status) == [('gone (404)',)]
    waits.clear()
    sw.run_cycle()
    assert len(waits) == 2  # a dead page costs one request, not two


def test_unseen_characters_in_patterns_search_and_misread_pages(web):
    url = 'https://shipping.example/a'
    web[url] = (200, _html('Do&shy;nau 5 €') + '<p>Be&shy;sucher: 7</p>')
    sw = crawler.SiteWatcher()
    site = sw.add_site(url, only_page=True)
    sw.run_cycle()
    assert len(db.search_page_versions('Do\u00adnau')) == 1 and db.search_counts('Do\u00adnau')[0] == 1
    conn = db.get_conn()
    conn.execute("UPDATE PageVersions SET read_as=NULL, read_from=NULL, content_hash='x', content_text=?",
                 ('Do\u00adnau 5 €\nBe\u00adsucher: 7'.encode().decode('latin-1'),))
    conn.execute('UPDATE Sites SET ignore_patterns=? WHERE id=?', ('Be\u00adsucher: \\d+', site))
    conn.commit()
    conn.close()
    sw.run_cycle()
    web[url] = (200, _html('Do&shy;nau 5 €') + '<p>Be&shy;sucher: 8</p>')
    sw.run_cycle()
    assert _all('SELECT * FROM Changes') == []


@pytest.mark.parametrize('meanwhile', ['maintenance', 'robots'])
def test_a_moved_page_is_told_once_after_a_detour(web, meanwhile):
    base = 'https://moved.example'
    web[base] = (200, 'Home <a href="/prices">P</a>')
    web[base + '/prices'] = (200, 'Price 5')
    sw = crawler.SiteWatcher()
    sw.add_site(base)
    sw.run_cycle()
    if meanwhile == 'maintenance':
        web[base + '/prices'] = (200, 'Back soon', base + '/maintenance')
        sw.run_cycle()
    web[base] = (200, 'Home <a href="/our-prices">P</a>')
    web[base + '/our-prices'] = (200, 'Price 5')
    web[base + '/prices'] = (200, 'Price 5', base + '/our-prices')
    if meanwhile == 'robots':
        web['robots'] = 'User-agent: *\nDisallow: /our-prices'
        sw.run_cycle()
        web['robots'] = ''
    sw.run_cycle()
    before = len(_all('SELECT id FROM Changes'))
    for price in (6, 7):
        web[base + '/our-prices'] = (200, 'Price %s' % price)
        web[base + '/prices'] = (200, 'Price %s' % price, base + '/our-prices')
        sw.run_cycle()
    assert len(_all('SELECT id FROM Changes')) == before + 2
    assert _all("SELECT status FROM Pages WHERE url LIKE '%/prices'") == [('redirects to %s/our-prices' % base,)]


@pytest.mark.parametrize('seed', range(20))
def test_moves_outages_and_slashes(web, monkeypatch, seed):
    """Whatever moves or fails: an edit is told once, a page is told gone only when it
    really is, and a stored address keeps its signed history."""
    base, rnd, events = 'https://moves.example', random.Random(seed), []
    connect = db.get_conn

    def quick():  # no waiting for the disk
        conn = connect()
        conn.execute('PRAGMA synchronous=OFF')
        return conn
    monkeypatch.setattr(db, 'get_conn', quick)
    monkeypatch.setattr(crawler, 'notify_change', events.append)
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hook.example')
    monkeypatch.setattr(crawler, '_post_webhook', lambda event, **kw: True)
    places = ['/a', '/b/', '/c?id=1']  # where each page is now; None: deleted
    texts, moved, count = ['Text 0', 'Text 1', 'Text 2'], {}, 3
    links = list(places)

    def serve(path, down=()):
        """(status, text, where) as a visitor gets it."""
        if path in down:
            return 503, '', path
        if path in places:
            return 200, texts[places.index(path)], path
        if path == '/':
            return 200, 'Home ' + ' '.join('<a href="%s">x</a>' % link for link in links), path
        return serve(moved[path], down) if path in moved else (404, '', path)

    def crawl(down=(), maintenance=False):
        web.clear()
        for path in {'/', '', *links, *moved, *filter(None, places)}:
            status, text, where = (200, 'Back soon', '/maintenance') if maintenance else serve(path or '/', down)
            web[base + path] = (status, text, base + where)
        events.clear()
        sw.run_cycle()
        for event in events:
            path = event['page_url'][len(base):]
            if event['event'] == 'gone':
                bare = path.rstrip('/')
                assert path and not maintenance
                assert not [place for place in places if place in (bare, bare + '/')], 'it is still there'
            elif not maintenance:
                told.append(event['added'])

    told = []
    sw = crawler.SiteWatcher()
    sw.add_site(base)
    crawl()
    for day in range(12):
        what, n = rnd.choice(['edit', 'slash', 'slash', 'move', 'delete', 'outage', 'outage', 'maintenance', 'nothing']), rnd.randrange(3)
        place, down = places[n], ()
        if place and what in ('slash', 'move') and not (what == 'slash' and '?' in place):
            new = (place[:-1] if place.endswith('/') else place + '/') if what == 'slash' else '/new%d' % day
            # The old address is dead, leads to the new one or to the homepage.
            moved.pop(new, None)
            target = rnd.choice([None, new, '/'])
            if target:
                moved[place] = target
            places[n] = links[n] = new
        elif place and what == 'delete' and places.count(None) < 2:
            places[n] = None
            if rnd.random() < .5:
                moved[place] = '/'
        elif what == 'outage':
            down = rnd.choice([('/',), tuple(filter(None, places)), ('/', *filter(None, places)), (rnd.choice(links),)])
        if rnd.random() < .5 or what in ('edit', 'maintenance'):
            for i in range(3) if what == 'maintenance' else [n]:
                texts[i], count = 'Text %d' % count, count + 1
        crawl(down, what == 'maintenance')
        if rnd.random() < .5:
            crawl()
    for _ in range(2):
        crawl()
    start = len(told)
    for i in range(3):
        texts[i] = 'Last %d' % i
    crawl()
    crawl()
    assert sorted(told[start:]) == ['Last %d' % i for i in range(3) if places[i]]
    real = [text for text in told if text.startswith('Text')]
    assert len(real) == len(set(real)), 'told twice'
    _cli(monkeypatch, 'verify')  # exits when one fails


def test_the_excerpt_of_a_long_page_shows_the_word_found(web):
    filler = '<br>'.join('particle %d' % i for i in range(2000))
    web['https://long.example/a'] = (200, 'İİİİ co\x02operate ' + filler + '<br>Our Café has art and sourdough<br>' + filler)
    sw = crawler.SiteWatcher()
    sw.add_site('https://long.example/a', only_page=True)
    sw.run_cycle()
    for query, marked in (('art', 'art'), ('cafe', 'Café'), ('zebra OR sourdough', 'sourdough')):
        snippet = db.search_page_versions(query)[0]['snippet']
        assert '<b>%s</b>' % marked in snippet and len(snippet) < 200


def _open_form(client, site_id):
    page = client.get('/site/%d/edit' % site_id).get_data(as_text=True)
    return {'active': 'on', 'crawl_delay': '1', 'was': re.search('name="was" value="([^"]+)"', page).group(1)}


def test_an_old_edit_form_does_not_undo_newer_settings(web):
    sw = crawler.SiteWatcher()
    site = sw.add_site('https://first.example/a', only_page=True)
    client = app.test_client()
    form, stale = _open_form(client, site), _open_form(client, site)
    for _ in range(2):  # a double click
        assert client.post('/site/%d/edit' % site, data={**form, 'css_selector': '#price'}).status_code == 302
    answer = client.post('/site/%d/edit' % site, data={**stale, 'css_selector': '', 'crawl_delay': '7'})
    assert answer.status_code == 409 and 'Not saved' in answer.get_data(as_text=True)
    assert _all('SELECT css_selector, crawl_delay FROM Sites') == [('#price', 1)]
    # The number of a removed site can go to a new one.
    form = _open_form(client, site)
    db.remove_site(site)
    assert sw.add_site('https://second.example/b', only_page=True, css_selector='#price') == site
    assert client.post('/site/%d/edit' % site, data={**form, 'css_selector': '#old'}).status_code == 409


def test_a_page_inside_this_network_is_not_read(web, monkeypatch):
    root, inside = 'https://pub.example', 'https://in.pub.example/router'
    web[root] = (200, _html('Home') + '<a href="%s">x</a>' % inside)
    web[inside] = (200, _html('Secret'))
    monkeypatch.setattr(crawler, 'is_private', lambda url: '//in.' in url)
    _sites_crawl(root)
    assert _all('SELECT status FROM Pages WHERE url="%s"' % inside) == [('not read (leads into this network)',)]
    assert len(_all('SELECT * FROM PageVersions')) == 1


def test_verify_sees_rows_with_an_id_below_one(web):
    from src import envelope
    web['https://low.example/a'] = (200, _html('A'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://low.example/a', only_page=True)
    sw.run_cycle()
    conn = db.get_conn()
    for forged in (-5, 2**63 - 1, -2**63):
        conn.execute("UPDATE PageVersions SET id=?, content_text='forged'", (forged,))
        conn.commit()
        counts, failures = envelope.verify_all()
        assert counts['checked'] == 1 and [f[0] for f in failures] == [forged]
    conn.close()


def test_no_terminal_commands_from_a_page():
    from src.main import format_change
    row = {'detected_at': '2026-12-29T01:02:03', 'url': 'u', 'removed_text': 'a\x1b]52;c;eA==\x07b', 'added_text': 'é\tc\x9b1m',
           'new_image_urls': None}
    assert format_change(row) == '2026-12-29 01:02 UTC  u\n  - a]52;c;eA==b\n  + é\tc1m'


def test_images_with_a_huge_base_stay_small():
    html = '<base href="http://x.example/%s/">' % ('a' * 100_000) + ''.join('<img src="%d.png">' % i for i in range(5000))
    images = utils.extract_image_urls(html, 'http://t.example/')
    assert len(images) == utils.MAX_IMAGES and images[0] == 'http://t.example/0.png'


def test_search_says_when_there_is_more(web, monkeypatch, capsys):
    root = 'https://many.example'
    web[root] = (200, _html('Home') + ''.join('<a href="/%d">x</a>' % i for i in range(4)))
    for i in range(4):
        web['%s/%d' % (root, i)] = (200, _html('Bread %d' % i))
    _sites_crawl(root)
    for limit, note in (('3', 'the best 3 of 4; --limit shows more\n'), ('4', '')):
        monkeypatch.setattr(sys, 'argv', ['main', 'search', 'bread', '--limit', limit])
        capsys.readouterr()
        main_module.main()
        out = capsys.readouterr()
        assert len(out.out.splitlines()) == int(limit) and out.err == note


@pytest.mark.parametrize('path, final', [('/caf%c3%a9', '/caf%C3%A9'), ('/café', '/caf%C3%A9'), ('/plain', '/plain')])
def test_a_deleted_page_that_redirects_home_is_gone_however_it_is_spelled(web, monkeypatch, path, final):
    root, sent = 'http://spell.example', []
    secure = 'https://spell.example'
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append((c['event'], c['page_url'])))
    web[root] = (200, _html('Home') + '<a href="%s">x</a>' % path, secure + '/')
    web[secure + path] = (200, _html('Article'), secure + final)
    _sites_crawl(root)
    web[secure + path] = (200, _html('Home'), secure + '/')
    crawler.SiteWatcher().run_cycle()
    assert sent == [('gone', secure + path)]


def test_one_page_however_it_is_spelled(web):
    def key(url):
        return utils.normalize_url(url, 't.example')
    assert key('http://t.example/caf%c3%a9') == key('http://t.example/café') == key('http://t.example/caf%C3%A9')
    assert key('http://t.example/a%2fb') != key('http://t.example/a/b')
    assert key('http://t.example/?t=%EA') != key('http://t.example/?t=%E8') != key('http://t.example/?t=è')
    assert key(key('http://t.example/a b/%c3?x=é&y=%EA')) == key('http://t.example/a b/%c3?x=é&y=%EA')
    # Keys stored by older versions are respelled once.
    site = db.add_site('http://t.example', 'http://t.example')
    page = db.upsert_page(site, 'http://t.example/caf%c3%a9', 'http://t.example/caf%c3%a9')
    tag = db.upsert_page(site, 'http://t.example/?t=%EA', 'http://t.example/?t=%EF%BF%BD')
    db.init_db()
    assert db.upsert_page(site, 'http://t.example/café', key('http://t.example/café')) == page
    assert db.upsert_page(site, 'http://t.example/?t=%EA', key('http://t.example/?t=%EA')) == tag


def test_diff_of_a_page_that_repeats_its_lines():
    cards = [line for i in range(60) for line in ('T-shirt %s' % 'SMLX'[i % 4], '$%d' % (10 + i % 3), 'In stock', 'Add to cart')]
    new = list(cards)
    new[41], new[122] = '$99', 'Sold out'
    added, removed = utils.compute_diff('\n'.join(cards), '\n'.join(new))
    assert (added, removed) == ('$99\nSold out', '%s\nIn stock' % cards[41])
    rnd = random.Random(1)
    for _ in range(300):  # against the textbook way
        a, b = ([rnd.choice('abc') for _ in range(rnd.randrange(9))] for _ in range(2))
        best = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
        for i, j in itertools.product(range(len(a)), range(len(b))):
            best[i + 1][j + 1] = best[i][j] + 1 if a[i] == b[j] else max(best[i][j + 1], best[i + 1][j])
        added, removed = utils._shortest_diff(a, b)
        assert (len(b) - len(added), len(a) - len(removed)) == (best[-1][-1],) * 2
        assert Counter(a) - Counter(removed) + Counter(added) == Counter(b)
    same = 'In stock\n' * 1900
    assert utils.compute_diff(same, same + 'x') == ('x', '')
    blocks = [['Card %d' % i, '$%d' % i, 'In stock', 'Buy'] for i in range(330)]
    turned = ['\n'.join(itertools.chain(*b)) for b in (blocks, blocks[::-1])]
    assert all(utils.compute_diff(*turned))  # only moved, still shown


def test_search_inside_a_sentence_without_spaces(web, monkeypatch, capsys):
    web['https://jp.example/a'] = (200, _html('この商品の価格は安いです <i>50%</i>'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://jp.example/a', only_page=True)
    sw.run_cycle()
    assert db.search_page_versions('価格')[0]['snippet'].startswith('この商品の<b>価格</b>は安い')
    assert db.search_counts('"安い" 商品')[0] == 1 and not db.search_page_versions('価格 高い')
    for query, found in (('価格 NOT 商品', 0), ('価格 NOT 高い', 1), ('高い OR 安い', 1), ('高い OR 東京', 0), ('価格*', 1), ('(価格)', 1), ('"の価格"', 1),
                         ('高い 商品 OR 価格 安い', 1), ('価格 NOT', 1), ('価格 %', 1), ('価格 _x', 0)):
        assert db.search_counts(query)[0] == found, query
    monkeypatch.setattr(sys, 'argv', ['main', 'search', '価格'])
    main_module.main()
    assert '価格は安い' in capsys.readouterr().out
    assert '<b>価格</b>' in app.test_client().get('/search?q=価格').get_data(as_text=True)


def test_a_giant_address_is_no_address():
    link = 'http://t.example/' + 'a' * 600_000
    assert crawler.extract_internal_links('<a href="%s">x</a><a href="/b">b</a>' % link, 'http://t.example', 't.example') == ['http://t.example/b']
    images = ''.join('<img src="?%d">' % i for i in range(2000)) + '<img src="http://t.example/b.png">'
    assert utils.extract_image_urls(images, link) == ['http://t.example/b.png']


def test_http_and_https_rows_of_an_old_database_are_not_gone(web, monkeypatch):
    sent = []
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append(c['event']))
    root, secure = 'http://two.example', 'https://two.example'
    web[root] = (200, _html('Home'))
    web[root + '/a'] = (200, _html('A'), secure + '/a')
    web[secure + '/a'] = (200, _html('A'))
    _sites_crawl(root)
    conn = db.get_conn()
    for u in (root + '/a', secure + '/a'):
        conn.execute("INSERT INTO Pages (site_id, url, normalized_url, status) VALUES (1, ?, ?, 'pending')", (u, u))
    conn.commit()
    conn.close()
    for _ in range(3):
        crawler.SiteWatcher().run_cycle()
    assert sent == [] and len(_all("SELECT id FROM Pages WHERE status='archived'")) == 2


def test_gone_is_reported_once_through_a_robots_block(web, monkeypatch):
    sent, rules = [], ['']
    monkeypatch.setattr(crawler, 'notify_change', lambda c: sent.append(c['event']))
    monkeypatch.setattr(crawler, 'fetch_robots', lambda *a: rules[0])
    url = 'https://rb.example/a'
    web[url] = (200, _html('A'))
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    web[url] = (404, '')
    for rules[0] in ('', 'User-agent: *\nDisallow: /', ''):
        sw.run_cycle()
    assert sent == ['gone']


def test_settings_saved_during_a_slow_webhook_are_not_hidden(web, monkeypatch):
    url = 'https://slow.example/a'
    web[url] = (200, _html('A'))
    monkeypatch.setattr(crawler, 'http_get', _with_etag(crawler.http_get))
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    web[url] = (200, _html('B'))
    monkeypatch.setattr(crawler, 'notify_change', lambda c: app.test_client().post(
        '/site/1/edit', data={'active': 'on', 'css_selector': 'h1'}))
    sw.run_cycle()
    assert _all('SELECT css_selector FROM Sites') == [('h1',)] and _all('SELECT etag FROM Pages') == [(None,)]


def _with_etag(get):
    def fetch(url, **kw):
        status, headers, body = get(url, **kw)
        return status, {**headers, 'etag': '"%s"' % len(body)}, body
    return fetch


@pytest.fixture
def hooked(web, monkeypatch):
    """One watched page and a webhook. hooked.sent: the events it took."""
    class Hook:
        url, sent, code = 'https://hk.example/a', [], 200
    hook = Hook()

    def post(url, json, timeout, stream):
        if hook.code == 200:
            hook.sent.append((json['event'], json['new_version_id']))
        return type('R', (), {'status_code': hook.code, 'close': lambda: None})
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'https://hook.example/x')
    monkeypatch.setattr(crawler.requests, 'post', post)
    web[hook.url] = (200, _html('A'))
    hook.watcher = crawler.SiteWatcher()
    hook.watcher.add_site(hook.url, only_page=True)
    hook.watcher.run_cycle()
    return hook


@pytest.mark.parametrize('page, event', [((200, _html('B')), ('changed', 2)), ((404, ''), ('gone', None))])
def test_an_event_survives_a_crash_before_it_is_sent(web, hooked, monkeypatch, page, event):
    def killed(change):
        raise KeyboardInterrupt
    web[hooked.url] = page
    with monkeypatch.context() as m:
        m.setattr(crawler, 'notify_change', killed)
        with pytest.raises(KeyboardInterrupt):
            hooked.watcher.run_cycle()
    for _ in range(2):
        crawler.SiteWatcher().run_cycle()
    assert hooked.sent == [event] and db.queued_webhooks() == []


def test_events_that_are_always_refused_do_not_hold_up_the_rest(hooked, monkeypatch):
    sent = []

    def post(url, json, timeout, stream):
        bad = json['page_url'].startswith('/bad')
        if not bad:
            sent.append(json['page_url'])
        return type('R', (), {'status_code': 500 if bad else 200, 'close': lambda: None})
    monkeypatch.setattr(crawler.requests, 'post', post)
    for page in ['/bad%d' % i for i in range(crawler.MAX_WEBHOOK_FAILURES)] + ['/x', '/y']:
        db.queue_webhook({'page_url': page})
    crawler.send_queued_webhooks()
    crawler.send_queued_webhooks()
    assert sent == ['/x', '/y'] and len(db.queued_webhooks()) == crawler.MAX_WEBHOOK_FAILURES


def test_a_change_waits_for_a_key_that_cannot_be_read(web, hooked, monkeypatch):
    web[hooked.url] = (200, _html('B'))

    def unreadable(data):
        raise PermissionError('keys')
    with monkeypatch.context() as m:
        m.setattr(crawler.crypto_asym, 'sign_bytes', unreadable)
        hooked.watcher.run_cycle()
    assert _all('SELECT status FROM Pages')[0][0].startswith('failed (the signing key')
    assert _all('SELECT status FROM Sites') == [('error',)] and hooked.sent == []
    hooked.watcher.run_cycle()
    from src import envelope
    assert hooked.sent == [('changed', 2)] and envelope.verify_all()[1] == []


def test_verify_names_a_key_it_cannot_use(hooked, monkeypatch):
    from src import crypto_asym
    if not crypto_asym._HAS_LIBSODIUM:
        pytest.skip('needs PyNaCl')
    monkeypatch.setattr(sys, 'argv', ['main', 'verify'])
    broken = db.DB_PATH.parent / 'empty_sk.hex'
    broken.write_text('')
    monkeypatch.setattr(crypto_asym, 'SK_PATH', broken)
    with pytest.raises(SystemExit) as e:
        main_module.main()
    assert 'signing key cannot be used' in str(e.value)


def test_a_failed_write_does_not_keep_the_database_locked(hooked, monkeypatch):
    held = []
    real = db.get_conn

    class Conn:
        """A connection whose commit fails, as while a reader holds the file."""
        def __init__(self):
            held.append(real())

        def __getattr__(self, name):
            return getattr(held[-1], name)

        def commit(self):
            raise sqlite3.OperationalError('database is locked')
    writes = [lambda: db.set_page_status(1, 'failed (x)'), lambda: db.mark_page_archived(1, 'now'), lambda: db.queue_webhook({}),
              lambda: db.upsert_page(1, 'https://hk.example/new', 'https://hk.example/new'), lambda: db.set_read(1, '', '')]
    for write in writes:
        with monkeypatch.context() as m:
            m.setattr(db, 'get_conn', Conn)
            with pytest.raises(sqlite3.OperationalError):
                write()
        conn = sqlite3.connect(db.DB_PATH, timeout=0)
        conn.execute('BEGIN EXCLUSIVE')  # raises while someone holds a lock
        conn.close()


def test_a_page_whose_site_was_added_again_during_the_fetch(web, hooked, monkeypatch):
    fetch = crawler.http_get

    def slow(url, **kw):
        if url == hooked.url:
            db.remove_site(1)
            other = 'https://hk.example/other'
            site = db.add_site(hooked.url, 'https://hk.example', discover=False)
            assert (site, db.upsert_page(1, other, other)) == (1, 1)
        return fetch(url, **kw)
    monkeypatch.setattr(crawler, 'http_get', slow)
    hooked.watcher.run_cycle()
    assert _all('SELECT COUNT(*) FROM PageVersions') == [(0,)] and _all('SELECT status FROM Pages') == [('pending',)]


def test_many_attributes_do_not_stall_the_main_article():
    article = '<p>%s</p>' % ('Long enough to be the main article, with commas. ' * 20)
    start = time.time()
    assert 'main article' in utils.extract_readable_text('<html><body><div %s>%s</div></body></html>' % (
        ' '.join('on%d="x"' % i for i in range(100000)), article))
    assert time.time() - start < 10


def test_a_selector_does_not_fit_plain_text(web, monkeypatch):
    url = 'https://sel.example/a'
    web[url] = (200, '<p id="price">$5</p>')
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True, css_selector='#price')
    sw.run_cycle()
    monkeypatch.setattr(crawler, 'http_get', lambda *a, **k: (200, {'content-type': 'text/plain'}, 'Maintenance'))
    sw.run_cycle()
    assert _all('SELECT content_text FROM PageVersions') == [('$5',)]
    assert _all('SELECT status FROM Pages') == [('no text in the watched part',)]


def test_same_etag_on_the_next_page_of_a_redirect(web, monkeypatch):
    url, target = 'https://tag.example/latest', ['/mon']

    def get(asked, etag=None, **kw):
        headers = {'content-type': 'text/html', 'etag': '"1"', 'x-final-url': 'https://tag.example' + target[0]}
        return (304, headers, '') if etag == '"1"' else (200, headers, _html('Page ' + target[0]))
    monkeypatch.setattr(crawler, 'http_get', get)
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    for target[0] in ('/mon', '/mon', '/tue', '/tue'):
        sw.run_cycle()
    assert len(_all('SELECT * FROM PageVersions')) == 2 and len(_all('SELECT * FROM Changes')) == 1


def test_a_new_version_drops_the_etag_of_the_old_one(web, hooked):
    db.mark_page_archived(1, 'now', ('"A"', None))
    db.insert_version_with_change(1, 1, 'now', 'B', 'h', [], prev_vid=1)  # and then a crash
    assert _all('SELECT etag FROM Pages') == [(None,)]


def test_events_of_a_removed_site_are_not_sent(hooked):
    db.queue_webhook({'site_id': 1, 'page_url': 'a'})
    db.queue_webhook({'site_id': 2, 'page_url': 'b'})
    db.remove_site(1)
    assert [r['body'] for r in db.queued_webhooks()] == ['{"site_id": 2, "page_url": "b"}']


def test_http_and_https_rows_of_one_page_are_read_once(web):
    root = 'http://tw.example'
    web[root] = (200, _html('Home'))
    for scheme in ('http', 'https'):
        web[scheme + '://tw.example/a'] = (200, _html('A'))
    _sites_crawl(root)
    conn = db.get_conn()
    for scheme in ('https', 'http'):
        conn.execute("INSERT INTO Pages (site_id, url, normalized_url) VALUES (1, ?, ?)", (scheme + '://tw.example/a',) * 2)
    conn.commit()
    conn.close()
    crawler.SiteWatcher().run_cycle()
    assert _all("SELECT url, status FROM Pages WHERE url LIKE '%/a' ORDER BY url") == [
        (root + '/a', 'archived'), ('https://tw.example/a', 'second address of a page')]


def test_a_webhook_that_never_finishes_its_answer(web, monkeypatch):
    import http.server
    import threading

    class Slow(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b'.')
                    done.wait(0.05)
            except OSError:
                done.set()

        def log_message(self, *a):
            pass
    done = threading.Event()
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Slow) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://127.0.0.1:%d/' % server.server_port)
        assert crawler._post_webhook({'page_url': 'a'}) is True
        assert done.wait(5)  # hung up on
        server.shutdown()


def test_a_site_with_an_accented_name():
    root, ascii_root = 'https://münchen.example', 'https://xn--mnchen-3ya.example'
    netloc = 'münchen.example'
    assert utils.is_site_url(ascii_root + '/a', netloc) and utils.is_site_url('https://www.xn--mnchen-3ya.example/a', netloc)
    assert not utils.is_site_url('https://xn--mnchen-3ya.example.evil.example/', netloc)
    assert utils.same_address(ascii_root + '/a', root + '/a', netloc)
    assert utils.normalize_url(ascii_root + '/a', netloc) == root + '/a'  # keys of older databases stay
    assert utils.is_site_url(root + ':8443/a', 'xn--mnchen-3ya.example:8443')


def test_robots_and_sitemaps_are_asked_for_as_the_sites_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'agent.db')
    monkeypatch.setattr(crawler.time, 'sleep', lambda s: None)
    asked = []
    monkeypatch.setattr(crawler, 'get_file', lambda url, ua, *a: asked.append((url, ua)) or (404, b''))
    monkeypatch.setattr(crawler, 'http_get', lambda url, ua=None, *a, **k: (200, {'content-type': 'text/html'}, _html('Hi')))
    sw = crawler.SiteWatcher()
    sw.add_site('https://agent.example', user_agent='Mine/1')
    sw.run_cycle()
    assert len(asked) >= 6 and {ua for _, ua in asked} == {'Mine/1'}


def test_adding_a_merged_site_again_finds_the_one_in_use(web):
    conn = db.get_conn()
    conn.execute("INSERT INTO Sites (id, root_url, normalized_root, active) VALUES (1, 'https://m.example', 'https://m.example', 0),"
                 " (2, 'https://m.example/menu', 'https://m.example', 1)")
    conn.commit()
    conn.close()
    assert db.add_site('https://m.example', 'https://m.example') == 2


def test_http_and_https_of_one_host_are_one_site(web):
    web['http://two.example'] = (200, _html('Home'))
    _sites_crawl('http://two.example')
    sw = crawler.SiteWatcher()
    assert sw.add_site('https://www.two.example') == 1 and 'already watched as http://two.example' in sw.notes[0]
    one = sw.add_site('http://two.example/desk', only_page=True)
    assert sw.add_site('https://two.example/desk', only_page=True) == one
    assert len(_all('SELECT * FROM Sites')) == 2


def test_the_second_address_wins_when_the_first_never_answered(web):
    web['http://plain.example'] = (200, _html('Home'))
    sw = crawler.SiteWatcher()
    for page in ('', '/desk'):
        web['http://plain.example/desk'] = (200, _html('Desk'))
        assert sw.add_site('https://plain.example' + page, only_page=bool(page)) == sw.add_site(
            'http://plain.example' + page, only_page=bool(page))
        assert sw.notes == []
    sw.run_cycle()
    assert _all('SELECT root_url FROM Sites') == [('http://plain.example',), ('http://plain.example/desk',)]
    assert len(_all('SELECT * FROM PageVersions')) == 2 and _all("SELECT * FROM Pages WHERE url LIKE 'https%'") == []


def test_crawl_delay_counts_per_host(web, monkeypatch):
    now, slept = [1000.0], []
    monkeypatch.setattr(crawler.time, 'time', lambda: now[0])
    monkeypatch.setattr(crawler.time, 'sleep', lambda s: slept.append(s) or now.__setitem__(0, now[0] + s))
    sw = crawler.SiteWatcher()
    for page in 'abc':
        web['https://shop.example/' + page] = (200, _html(page))
        sw.add_site('https://shop.example/' + page, only_page=True)
    sw.run_cycle()
    assert slept == [1, 1]


def test_an_https_switch_has_no_new_images():
    names = {utils.image_name(s + 'a.example/i.jpg?v=2') for s in ('http://', 'https://', 'https://www.')}
    assert len(names) == 1 and utils.image_name('https://b.example/i.jpg') not in names


def test_changes_of_an_unknown_site(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['main', 'changes', '--site', '99999'])
    with pytest.raises(SystemExit, match='no site with id 99999'):
        main_module.main()


def test_a_bare_name_keeps_http(web):
    web['http://nas.example'] = (200, _html('Home'))
    sw = crawler.SiteWatcher()
    assert sw.add_site('http://nas.example') == sw.add_site('nas.example', css_selector='p')
    assert _all('SELECT root_url, css_selector FROM Sites') == [('http://nas.example', 'p')]


def test_watches_on_one_slow_host_let_other_hosts_go_first(web, monkeypatch):
    order = []
    monkeypatch.setattr(crawler.SiteWatcher, 'crawl_site', lambda self, row: order.append(row['root_url']))
    sw = crawler.SiteWatcher()
    for url in ('https://slow.example/1', 'https://www.slow.example/2', 'https://slow.example/3', 'https://b.example/1', 'https://b.example/2'):
        sw.add_site(url, only_page=True)
    sw.run_cycle()
    assert [u[-1] for u in order] == ['1', '1', '2', '2', '3']


def test_letters_misread_by_an_older_version_are_no_change(web):
    url = 'https://old.example/a'
    web[url] = (200, _html('Bread costs £5 today') + '<p>Milk £2</p>')
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    conn = db.get_conn()

    def as_before():
        conn.execute("UPDATE PageVersions SET read_as=NULL, read_from=NULL, content_hash='x',"
                     " content_text='Bread costs Â£5 today\nMilk Â£2' WHERE id=(SELECT MAX(id) FROM PageVersions)")
        conn.commit()
    as_before()
    sw.run_cycle()
    assert _all('SELECT * FROM Changes') == [] and '£2' in _all('SELECT content_text FROM PageVersions ORDER BY id')[-1][0]
    web[url] = (200, _html('Bread costs £6 today') + '<p>Milk £2</p>')
    sw.run_cycle()
    conn.close()
    assert _all('SELECT added_text, removed_text FROM Changes') == [('Bread costs £6 today', 'Bread costs £5 today')]


def test_a_304_tells_that_a_page_does_not_redirect(web, monkeypatch):
    url = 'https://etag.example/a'
    web[url] = (200, _html('A'))
    sw = crawler.SiteWatcher()
    sw.add_site(url, only_page=True)
    sw.run_cycle()
    conn = db.get_conn()
    conn.execute('UPDATE PageVersions SET read_as=NULL, read_from=NULL')
    conn.commit()
    conn.close()
    monkeypatch.setattr(crawler, 'http_get', lambda *a, **k: (304, {'x-final-url': url}, ''))
    sw.run_cycle()
    assert _all('SELECT read_as, read_from FROM PageVersions') == [(None, '')]


def test_www_lost_by_an_older_version_comes_back(web):
    conn = db.get_conn()
    conn.execute("INSERT INTO Sites (id, root_url, normalized_root) VALUES (1, 'https://www.w.example', 'https://w.example')")
    conn.execute("INSERT INTO Pages (site_id, url, normalized_url) VALUES (1, 'https://w.example', 'https://w.example/')")
    conn.commit()
    assert db.add_site('https://www.w.example', 'https://www.w.example') == 1
    assert _all('SELECT normalized_root FROM Sites') == [('https://www.w.example',)]
    conn.execute("UPDATE Sites SET normalized_root='https://w.example'")
    conn.commit()
    conn.close()
    db.init_db()
    assert _all('SELECT normalized_root FROM Sites') == [('https://www.w.example',)]


def test_a_read_only_database_is_no_good_crawl(web, monkeypatch):
    sw = crawler.SiteWatcher()
    real = db.get_conn

    def read_only():
        conn = real()
        conn.execute('PRAGMA query_only=1')
        return conn
    monkeypatch.setattr(db, 'get_conn', read_only)
    with pytest.raises(sqlite3.OperationalError, match='readonly'):
        sw.run_cycle()


def test_links_that_are_no_pages_are_left_out():
    root = 'https://l.example'
    hrefs = ['/administration/budget', '/blog/search-tips', '/admin/', '/login.php', '/search?q=x', '/?add-to-cart=1', '/a']
    html = ''.join('<a href="%s">x</a>' % h for h in hrefs)
    assert set(crawler.extract_internal_links(html, root, 'l.example')) == {root + p for p in ('/administration/budget', '/blog/search-tips', '/a')}
    sids = {utils.normalize_url(root + '/viewforum.php?f=1&sid=' + c * 32, 'l.example') for c in 'ab'}
    assert sids == {root + '/viewforum.php?f=1'} and 'sid=12' in utils.normalize_url(root + '/story?sid=12', 'l.example')


def test_neighbouring_tags_are_two_words():
    def text(html):
        return utils.extract_page_text(html)
    assert text('<div><span>Oak table</span><span>In stock</span></div>') == 'Oak table In stock'
    assert text('<p><a><span>$29.00</span></a><a>Add to cart</a></p>') == '$29.00 Add to cart'
    assert text('<p><b>W</b>alnut, 5<sup>th</sup></p>') == 'Walnut, 5th'
    assert text('<pre><i>a</i><i>(</i></pre>') == 'a('


def test_a_long_list_in_a_new_order_shows_where():
    rows = ['row %d' % i for i in range(2500)]
    assert utils.compute_diff('\n'.join(rows), '\n'.join(rows[::-1])) == ('row 2499', 'row 0')


def test_a_bare_www_name_replaces_one_that_never_answered(web):
    sw = crawler.SiteWatcher()
    assert sw.add_site('w3.example') == sw.add_site('www.w3.example')
    assert _all('SELECT normalized_root FROM Sites') == [('https://www.w3.example',)]


def test_a_crawl_cut_short_says_so(web, monkeypatch, capsys):
    root = 'https://big.example'
    web[root] = (200, _html('Home') + '<a href="/a">a</a><a href="/b">b</a>')
    web[root + '/a'] = web[root + '/b'] = (200, _html('A'))
    crawler.SiteWatcher().add_site(root)
    monkeypatch.setattr(crawler, 'MAX_SITE_SECONDS', -1)
    capsys.readouterr()
    _cli(monkeypatch, 'run', '--once')
    assert '1 not read yet' in capsys.readouterr().out
    _cli(monkeypatch, 'status')
    assert '1 not read yet' in capsys.readouterr().out
    conn = db.get_conn()
    conn.execute('UPDATE Sites SET active=0')
    conn.commit()
    conn.close()
    page = app.test_client().get('/site/1').get_data(as_text=True)
    assert '(turned off)' in page and 'not read yet' in page


def test_run_goes_on_when_nobody_reads_its_output(web, monkeypatch):
    class Gone:
        def write(self, text):
            raise BrokenPipeError

        flush = write
    cycles = []
    monkeypatch.setattr(crawler.SiteWatcher, 'run_cycle', lambda self: cycles.append(1))
    monkeypatch.setattr(sys, 'stdout', Gone())
    _cli(monkeypatch, 'run', '--once')
    assert cycles == [1]


@pytest.mark.parametrize('text', ['Café, £5 – „ja“ à la carte', 'Есть, 100 ₽', '価格 五百円', 'żółty 5 zł', 'Crème 6 € / Next →'])
def test_only_misread_letters_count_as_misread(text):
    for enc in ('latin-1', 'cp1252', 'mac_roman'):
        assert utils.was_misread(text.encode().decode(enc, 'replace'), text)
    assert utils.was_misread(text.encode().decode('latin-1').replace('â\x86\x92', '→'), text)  # &rarr; was read right
    for i, c in enumerate(text):
        edited = text[:i] + text[i + 1:]
        assert c == ' ' or not utils.was_misread(text, edited) and not utils.was_misread(edited, text)
    assert not utils.was_misread(text, text)


def test_windows_1252_read_as_latin_1_is_misread():
    text = 'Bread “fresh” – only €5'
    assert utils.was_misread(text.encode('cp1252').decode('latin-1'), text)
    assert not utils.was_misread(text, text.replace('€', ''))
    assert not utils.was_misread('Read more', 'Read more…')
    assert not utils.was_misread('Read more…', 'Read more')


def test_edits_that_only_change_other_letters_are_not_misread():
    for old, new in [('Открыто в субботу', 'Открыто в воскресенье'), ('Нет в наличии, 100', 'Есть, 100'), ('стоит 5½ рублей', 'стоит 5 рублей'),
                     ('£5½', '£5'), ('Café', 'Cafè'), ('Café Â£5', 'Cafés £5'), ('5 €', '5 £')]:
        assert not utils.was_misread(old, new)


@pytest.mark.skipif(sys.platform != 'linux', reason='ru_maxrss counts in other units elsewhere')
def test_a_sitemap_full_of_namespaces_stays_small(tmp_path):
    # In a process of its own: the memory lxml takes is not Python's to count.
    code = '''
import resource
from src import crawler
names = ' '.join('xmlns:a%d="u%d"' % (i, i) for i in range(6000))
page = '<url xmlns:b="c"><loc xmlns:d="e">https://n.example/a</loc></url>'
sitemap = ('<urlset %s>%s</urlset>' % (names, page * 3000)).encode()
crawler.get_file = lambda url, *a: (200, sitemap) if url.endswith('/sitemap.xml') else (404, b'')
crawler.leads_inside = lambda *a: False
before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print(crawler.parse_sitemap_urls('https://n.example'), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before < 200_000)
'''
    env = {**os.environ, 'WPS_DB_PATH': str(tmp_path / 'x.db'), 'WPS_LOG_DIR': str(tmp_path)}
    done = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout == "['https://n.example/a'] True\n", done.stderr


def test_ignore_patterns_do_not_hang_on_endless_lines():
    ignore = utils.compile_ignore_patterns('\\d+ views\n^Updated.*$')
    start = time.time()
    text = 'Updated now\n12 views\n%s\nUpdated then\nPrice 5' % ('1' * 300_000)
    assert utils.drop_ignored(text, ignore) == '1' * 300_000 + '\nPrice 5'
    assert time.time() - start < 10
    for spaces, kept in ((utils.MAX_IGNORE_LINE - 7, ''), (utils.MAX_IGNORE_LINE - 6, '7 views')):
        assert utils.drop_ignored('x' * spaces + '7 views', ignore) == 'x' * spaces + kept


def test_no_other_website_can_frame_the_pages():
    r = app.test_client().get('/')
    assert r.headers['X-Frame-Options'] == 'DENY' and "frame-ancestors 'none'" in r.headers['Content-Security-Policy']


def test_a_removed_site_leaves_no_text_in_the_file(web):
    for name in ('secretword', 'otherword'):
        web['https://%s.example/a' % name] = (200, _html(' '.join('%s%d' % (name, i) for i in range(500))))
        crawler.SiteWatcher().add_site('https://%s.example/a' % name, only_page=True)
    crawler.SiteWatcher().run_cycle()
    assert b'secretword' in db.DB_PATH.read_bytes()
    db.remove_site(1)
    left = db.DB_PATH.read_bytes()
    assert b'secretword' not in left and b'otherword' in left and db.search_counts('otherword7')[0] == 1


def test_a_nul_in_a_text_file_is_dropped(web, monkeypatch):
    monkeypatch.setattr(crawler, 'http_get', lambda *a, **k: (200, {'content-type': 'text/plain'}, 'alpha\0 beta'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://nul.example/t', only_page=True)
    sw.run_cycle()
    assert _all('SELECT content_text FROM PageVersions') == [('alpha beta',)]


def test_an_address_cannot_add_lines_to_the_output():
    assert main_module.printable('https://a.example/\n9 changes\x1b]0;x') == 'https://a.example/9 changes]0;x'


def test_a_full_disk_leaves_no_half_written_key(tmp_path, monkeypatch):
    from src import crypto_asym
    monkeypatch.setattr(crypto_asym, 'KEY_DIR', tmp_path)
    monkeypatch.setattr(crypto_asym, 'SK_PATH', tmp_path / 'sk')
    monkeypatch.setattr(crypto_asym, 'VK_PATH', tmp_path / 'vk')

    def full(path, text):
        path.touch()
        raise OSError(28, 'No space left on device')
    with monkeypatch.context() as m:
        m.setattr(type(tmp_path), 'write_text', full)
        with pytest.raises(OSError):
            crypto_asym.ensure_keypair()
    assert not (tmp_path / 'sk').exists()
    first = crypto_asym.ensure_keypair()
    assert crypto_asym.ensure_keypair() == first


def test_a_tag_written_in_a_page_does_not_make_the_results_bold(web):
    web['https://tags.example/a'] = (200, _html('Write &lt;b&gt; for bold, versionword'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://tags.example/a', only_page=True)
    sw.run_cycle()
    html = app.test_client().get('/search?q=versionword').get_data(as_text=True)
    assert html.count('<b>') == html.count('</b>') and 'versionword</b>' in html


def test_no_text_on_a_main_article_site_names_the_whole_page(web):
    web['https://bakery.example/a'] = (200, '<html><body></body></html>')
    sw = crawler.SiteWatcher()
    sw.add_site('https://bakery.example/a', only_page=True)
    sw.run_cycle()
    site = app.test_client().get('/site/1').get_data
    assert 'drawn by JavaScript' in site(as_text=True) and 'watch the whole page' not in site(as_text=True)
    conn = db.get_conn()
    conn.execute('UPDATE Sites SET whole_page=0')
    conn.commit()
    conn.close()
    assert 'watch the whole page' in app.test_client().get('/site/1').get_data(as_text=True)


def test_a_sitemap_with_an_undeclared_prefix_is_read():
    page = '<url><loc>https://p.example/%s</loc><image:image><image:loc>https://p.example/i.png</image:loc></image:image></url>'
    sitemap = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s</urlset>' % (page % 'a' + page % 'b')
    declared = sitemap.replace('<urlset ', '<urlset xmlns:image="http://www.google.com/schemas/sitemap-image/1.1" ')
    for text in (sitemap, declared):
        assert crawler.sitemap_locs(text.encode()) == [('url', 'https://p.example/a'), ('url', 'https://p.example/b')]


def test_a_slow_webhook_gets_every_event(web, monkeypatch):
    posts, needs = [], [15]

    class Answer:
        status_code = 200
        close = staticmethod(lambda: None)

    def post(url, json, timeout, stream):
        posts.append(json['page_url'][-1])
        if timeout[1] < needs[0]:
            raise crawler.requests.ReadTimeout()
        return Answer()
    monkeypatch.setattr(crawler.requests, 'post', post)
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'http://hooks.test/x')
    for name in 'abc':
        db.queue_webhook({'page_url': name})
    needs[0] = 60
    for _ in range(3):
        crawler.send_queued_webhooks()
    assert posts == ['a', 'b', 'c'] and len(db.queued_webhooks()) == 3  # the first does not block the others
    needs[0] = 15
    crawler.send_queued_webhooks()
    assert posts[3:] == ['a', 'b', 'c'] and db.queued_webhooks() == []
    crawler.notify_change({'page_url': 'd'})
    crawler.notify_change({'page_url': 'e'})
    assert posts[6:] == ['d'] and len(db.queued_webhooks()) == 2  # during a crawl only one is waited for
    crawler.send_queued_webhooks()
    assert posts[7:] == ['d', 'e'] and db.queued_webhooks() == []


@pytest.mark.parametrize('check, last, code', [('ok', 'COMMIT;', 0), ('ok', 'ROLLBACK; -- due to errors', 1), ('malformed', 'COMMIT;', 1)])
def test_a_broken_backup_is_not_called_complete(tmp_path, check, last, code):
    command = tmp_path / 'sqlite3'
    command.write_text('#!/bin/sh\ncase "$*" in *quick_check*) echo %s;; *) echo "%s";; esac\n' % (check, last))
    command.chmod(0o755)
    (tmp_path / 'w.db').write_text('x')
    env = {'PATH': '%s:%s' % (tmp_path, os.environ['PATH']), 'WPS_DB_PATH': str(tmp_path / 'w.db'), 'BACKUP_DIR': str(tmp_path / 'b')}
    done = subprocess.run(['bash', 'scripts/backup_db.sh'], env=env, capture_output=True, text=True)
    assert done.returncode == code and ('complete' in done.stdout) == (code == 0)
    assert len(list((tmp_path / 'b').iterdir())) == 1 - code


def test_removing_a_site_does_not_read_all_changes_again_and_again(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'i.db')
    db.init_db()
    conn = db.get_conn()
    for column in ('page_version_old_id', 'page_version_new_id'):
        plan = conn.execute('EXPLAIN QUERY PLAN SELECT 1 FROM Changes WHERE %s=?' % column, (1,)).fetchone()['detail']
        assert 'USING' in plan and 'INDEX' in plan, plan
    conn.close()


def test_run_goes_on_every_two_hours(monkeypatch):
    now, starts = [1000.0], []

    def cycle(self):
        starts.append(now[0])
        now[0] += 600
        if len(starts) == 1:
            raise OSError('disk full')
        if len(starts) == 3:
            now[0] -= 86400  # the clock is set back
        if len(starts) == 4:
            raise KeyboardInterrupt
        return False
    monkeypatch.setattr(crawler.SiteWatcher, 'run_cycle', cycle)
    monkeypatch.setattr(main_module.time, 'time', lambda: now[0])
    monkeypatch.setattr(main_module.time, 'sleep', lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(sys, 'argv', ['x', 'run'])
    with pytest.raises(KeyboardInterrupt):
        main_module.main()
    assert [b - a for a, b in zip(starts, starts[1:3])] == [7200, 7200] and starts[3] == starts[2] + 600 - 86400


def test_the_page_typed_is_watched_with_its_site(web):
    web['https://docs.example'] = (404, '')
    web['https://docs.example/docs/'] = (200, _html('Install'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://docs.example/docs/')
    sw.run_cycle()
    assert [r[0] for r in _all("SELECT url FROM Pages WHERE status='archived'")] == ['https://docs.example/docs/']


@pytest.mark.parametrize('typed', ['https://soon.example/jobs/', 'http://soon.example/jobs/'])
def test_the_page_typed_may_come_up_later(web, typed):
    web['https://soon.example'] = (200, _html('Home'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://soon.example')
    sw.run_cycle()
    sw.add_site(typed)
    sw.run_cycle()
    sw.run_cycle()
    assert _all("SELECT url, status FROM Pages WHERE url LIKE '%jobs%'") == [('https://soon.example/jobs/', 'gone (404)')]
    web['https://soon.example/jobs/'] = (200, _html('Baker wanted'))
    sw.run_cycle()
    assert _all("SELECT url, status FROM Pages WHERE url LIKE '%jobs%'") == [('https://soon.example/jobs/', 'archived')]


def test_a_subdomain_has_rules_of_its_own(web, monkeypatch):
    asked = []

    def rules(origin, ua=None):
        asked.append(origin)
        return 'User-agent: *\nDisallow: /internal/' if 'help.' in origin else ''
    monkeypatch.setattr(crawler, 'fetch_robots', rules)
    links = ''.join('<a href="https://%s">x</a>' % u for u in ('help.co.example/internal/t', 'help.co.example/faq', 'co.example/internal/ok'))
    web['https://co.example'] = (200, _html('Home') + links)
    for u in ('help.co.example/internal/t', 'help.co.example/faq', 'co.example/internal/ok'):
        web['https://' + u] = (200, _html('Text of ' + u))
    sw = crawler.SiteWatcher()
    sw.add_site('https://co.example')
    asked.clear()
    sw.run_cycle()
    assert dict(_all('SELECT url, status FROM Pages')) == {
        'https://co.example': 'archived', 'https://co.example/internal/ok': 'archived',
        'https://help.co.example/faq': 'archived', 'https://help.co.example/internal/t': 'blocked by robots.txt'}
    assert asked == ['https://co.example', 'https://help.co.example']


def test_a_subdomain_is_not_read_without_its_rules_and_at_its_own_pace(web, monkeypatch):
    answer = {'https://help.co.example': 'User-agent: *\nCrawl-delay: 40'}
    monkeypatch.setattr(crawler, 'fetch_robots', lambda origin, ua=None: answer.get(origin, ''))
    web['https://co.example'] = (200, _html('Home') + '<a href="https://help.co.example/a">a</a><a href="/b">b</a>')
    web['https://help.co.example/a'], web['https://co.example/b'] = (200, _html('A')), (200, _html('B'))
    sw, delays = crawler.SiteWatcher(), []
    monkeypatch.setattr(sw, '_maybe_sleep', lambda host, delay: delays.append(delay))
    sw.add_site('https://co.example')
    sw.run_cycle()
    assert sorted(delays[-3:]) == [1, 1, 40]
    answer['https://help.co.example'] = None  # 503
    web['https://help.co.example/a'] = (200, _html('Changed'))
    sw.run_cycle()
    assert _all("SELECT status FROM Pages WHERE url LIKE '%help%'") == [('failed (robots.txt could not be read)',)]
    assert _all('SELECT COUNT(*) FROM Changes') == [(0,)]


def test_search_filters_add_up(web):
    for name in 'ab':
        web['https://%s.example/x' % name] = (200, _html('commonword'))
        crawler.SiteWatcher().add_site('https://%s.example/x' % name, only_page=True)
    crawler.SiteWatcher().run_cycle()
    month = _all('SELECT archived_at FROM PageVersions')[0][0][:7]
    page = app.test_client().get('/search?q=commonword&site=1').get_data(as_text=True)
    assert 'q=commonword&date=%s&site=1"' % month in page
    page = app.test_client().get('/search?q=commonword&date=' + month).get_data(as_text=True)
    assert 'q=commonword&site=2&date=%s"' % month in page


def test_adding_a_page_again_says_that_it_keeps_its_selector(web):
    sw = crawler.SiteWatcher()
    sw.add_site('https://lamp.example/a', only_page=True, css_selector='#price')
    assert sw.notes == []
    sw.add_site('https://lamp.example/a', only_page=True)
    assert len(sw.notes) == 1 and 'keeps its selector #price' in sw.notes[0]


def test_images_belong_to_the_selected_part_and_have_no_session():
    html = '<div id="p"><img src="/a.jpg"><p><img src="/b.jpg"></p></div><img src="/rug.jpg"><img id="q" src="/c.jpg">'
    assert utils.extract_image_urls(html, 'https://s.example/', '#p, #q') == ['https://s.example/%s.jpg' % n for n in 'abc']
    assert len(utils.extract_image_urls(html, 'https://s.example/')) == 4
    one, two = ('https://f.example/file.php?id=31&sid=' + c * 32 for c in 'ab')
    assert utils.image_name(one) == utils.image_name(two) != utils.image_name(one.replace('31', '32'))
    assert utils.image_name('https://f.example/i.php?sid=5') != utils.image_name('https://f.example/i.php?sid=6')


def test_run_says_when_there_is_nothing_to_watch(web, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['x', 'run', '--once'])
    main_module.main()
    assert 'No site to watch in %s' % db.DB_PATH in capsys.readouterr().out
    web['https://a.example'] = (200, _html('Home'))
    crawler.SiteWatcher().add_site('https://a.example')
    main_module.main()
    assert 'No site' not in capsys.readouterr().out


def test_a_cycle_over_two_hours_is_followed_by_a_break(monkeypatch):
    now, starts = [0.0], []

    def cycle(self):
        starts.append(now[0])
        now[0] += 7800  # 2 h 10 min
        if len(starts) == 3:
            raise KeyboardInterrupt
        return False
    monkeypatch.setattr(crawler.SiteWatcher, 'run_cycle', cycle)
    monkeypatch.setattr(main_module.time, 'time', lambda: now[0])
    monkeypatch.setattr(main_module.time, 'sleep', lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(sys, 'argv', ['x', 'run'])
    with pytest.raises(KeyboardInterrupt):
        main_module.main()
    assert starts == [0, 4 * 3600, 8 * 3600]


def test_two_first_starts_share_one_key(tmp_path):
    code = 'from src import crypto_asym; print(crypto_asym.ensure_keypair()[1].encode().hex())'
    env = {**os.environ, 'WPS_KEY_DIR': str(tmp_path / 'k')}
    runs = [subprocess.Popen([sys.executable, '-c', code], env=env, stdout=subprocess.PIPE, text=True) for _ in range(6)]
    assert len({r.communicate(timeout=60)[0] for r in runs}) == 1 and all(r.returncode == 0 for r in runs)
    assert sorted(p.name for p in (tmp_path / 'k').iterdir()) == ['ed25519_sk.hex', 'ed25519_vk.hex']


def test_typed_pages_survive_a_correction_of_the_address(web):
    sw = crawler.SiteWatcher()
    sw.add_site('https://pair.example?u=/b')
    sw.add_site('https://pair.example//x')
    sw.add_site('https://pair.example/docs/')
    sw.add_site('http://www.pair.example/news?p=1')
    web['http://www.pair.example'] = (200, _html('Home'))
    web['http://www.pair.example/docs/'], web['http://www.pair.example/news?p=1'] = (200, _html('Docs')), (200, _html('News'))
    sw.run_cycle()
    assert sorted(_all('SELECT url, status FROM Pages')) == [
        ('http://www.pair.example' + u, status) for u, status in (('', 'archived'), ('//x', 'gone (404)'), ('/?u=/b', 'gone (404)'), ('/docs/', 'archived'), ('/news?p=1', 'archived'))]


def test_a_login_in_the_address_keeps_its_capitals():
    assert utils.normalize_root('http://Bob:SeCret@Host.example:81/x') == 'http://Bob:SeCret@host.example:81'
    assert utils.normalize_url('http://Host.example/x', 'Bob:SeCret@host.example') == 'http://Bob:SeCret@host.example/x'
    assert utils.normalize_root('http://Host.example/x') == 'http://host.example'
    assert utils.is_site_url('http://host.example/x', 'bob:secret@host.example')
    assert not utils.is_site_url('http://host.example@evil.example/x', 'bob:secret@host.example')


def test_the_login_goes_to_the_site_itself_and_nowhere_else():
    root = 'https://Bob:SeCret@site.example'
    assert crawler.with_login(root, 'https://www.site.example/a?b=1') == 'https://Bob:SeCret@www.site.example/a?b=1'
    for other in ('http://site.example/a', 'https://site.example:8443/a', 'https://sub.site.example/a', 'https://site.example.evil/a', 'https://eve:x@site.example/a'):
        assert crawler.with_login(root, other) == other
    assert crawler.with_login('https://site.example', 'https://site.example/a') == 'https://site.example/a'
    for link in ('http://münchen.example/a', 'http://xn--mnchen-3ya.example/a'):
        assert crawler.with_login('http://u:p@münchen.example', link) == link.replace('://', '://u:p@')


def test_a_name_with_an_umlaut_is_the_same_site_in_both_spellings(web, monkeypatch):
    """While robots.txt could not be read, its own links counted as another host's."""
    root, prices = 'https://südshop.example', 'https://xn--sdshop-3ya.example/prices'
    monkeypatch.setattr(crawler, 'fetch_robots', lambda *a: None)
    web[root] = (200, _html('Home') + '<a href="%s">p</a>' % prices)
    web[prices] = (200, _html('Lamp 5'))
    _sites_crawl(root)
    assert dict(_all('SELECT url, status FROM Pages')) == {root: 'archived', prices: 'archived'}
    assert list(crawler.pages_to_watch(root, [prices.replace('https', 'http')])) == [prices]


def test_a_site_behind_a_login_is_watched_whole(tmp_path, monkeypatch):
    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            root = 'http://' + self.headers['Host']
            page = {'/robots.txt': 'Sitemap: %s/index.xml' % root,
                    '/index.xml': '<sitemapindex><sitemap><loc>%s/pages.xml</loc></sitemap></sitemapindex>' % root,
                    '/pages.xml': '<urlset><url><loc>%s/c</loc></url></urlset>' % root,
                    '/': '<p>Home</p><a href="%s/a">a</a> <a href="/b">b</a>' % root}.get(self.path, '<p>Page %s</p>' % self.path)
            allowed = self.headers.get('Authorization') == 'Basic ' + base64.b64encode(b'Bob:pw').decode()
            moved = self.path == '/a'
            self.send_response(401 if not allowed else 302 if moved else 404 if 'sitemap' in self.path else 200)
            if moved:
                self.send_header('Location', root + '/a2')
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(page.encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 's.db')
    monkeypatch.setattr(crawler.time, 'sleep', lambda s: None)
    db.init_db()
    site = 'http://Bob:pw@127.0.0.1:%d' % server.server_port
    try:
        sw = crawler.SiteWatcher()
        sw.add_site(site)
        sw.run_cycle()
    finally:
        server.shutdown()
        server.server_close()
    assert sorted(_all('SELECT url, status FROM Pages')) == [(site + p, 'archived') for p in ('', '/a', '/b', '/c')]


def test_a_host_typed_with_capitals_is_the_site_itself(web, monkeypatch):
    monkeypatch.setattr(crawler, 'fetch_robots', lambda origin, ua=None: None)
    web['https://Host.example/a'] = web['https://host.example/a'] = (200, _html('Text'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://Host.example/a', only_page=True)
    sw.run_cycle()
    assert _all('SELECT status FROM Pages') == [('archived',)]


def test_a_full_disk_in_the_search_index_is_no_stored_version(web, monkeypatch):
    class Full(sqlite3.Connection):
        def cursor(self):
            return super().cursor(FullCursor)

    class FullCursor(sqlite3.Cursor):
        def execute(self, sql, *args):
            if sql.startswith('INSERT INTO PageVersionsFTS'):
                self.connection.rollback()  # what SQLite does by itself
                raise sqlite3.OperationalError('database or disk is full')
            return super().execute(sql, *args)
    web['https://disk.example/a'] = (200, _html('Text'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://disk.example/a', only_page=True)
    connect = sqlite3.connect
    with monkeypatch.context() as m:
        m.setattr(db.sqlite3, 'connect', lambda *a, **k: connect(*a, **{**k, 'factory': Full}))
        sw.run_cycle()
    # "archived", with its ETag, meant 304 from then on and a page never stored.
    assert _all('SELECT COUNT(*) FROM PageVersions') == [(0,)] and _all('SELECT status, last_archived FROM Pages') != [('archived', None)]
    assert _all("SELECT 1 FROM Pages WHERE status='archived'") == []


def test_a_broken_sitemap_is_read_up_to_the_break():
    entry = '<url><loc>https://b.example/%d</loc></url>'
    whole = ('<urlset>' + ''.join(entry % i for i in range(3000)) + '</urlset>').encode()
    assert len(crawler.sitemap_locs(whole)) == 3000
    assert len(crawler.sitemap_locs(whole[:-60])) == 2999
    assert crawler.sitemap_locs(b'<urlset>' + b'x<' * 5000 + b'>' * 5000) == []
    shop = entry.replace('</url>', '<c><![CDATA[<b>Lamp</b> size < 5]]></c><!-- <old><b> --></url>')
    assert len(crawler.sitemap_locs(('<urlset>' + ''.join(shop % i for i in range(3000)) + '</urlset>').encode())) == 3000


def test_a_wider_selector_gets_no_advice_to_watch_both(web):
    sw = crawler.SiteWatcher()
    sw.add_site('https://sel.example/a', only_page=True, css_selector='#price')
    sw.add_site('https://sel.example/a', only_page=True, css_selector='#price, #stock')
    assert sw.notes == ['it was already watched with the selector #price; that is now #price, #stock']
    sw.add_site('https://sel.example/a', only_page=True, css_selector='.old')
    assert sw.notes[0].endswith('To watch both, use "#price, #stock, .old"')


def test_a_forum_from_an_old_database_is_read_once_per_page(web):
    root = 'https://forum.example'
    topic = root + '/viewtopic.php?t=1'
    web[root] = (200, _html('Home'))
    sw = crawler.SiteWatcher()
    site_id = sw.add_site(root)
    # Older versions stored each link with a new session id as a page of its own.
    for n in range(4):
        url = topic + '&sid=%032x' % n
        web[url] = (200, _html('Old'))
        page_id = db.upsert_page(site_id, url, url)
        with db.writing() as conn:
            db._insert_version(conn.cursor(), site_id, page_id, '2026-12-01T00:00:00', 'Old', utils.hash_text('Old'), [])
    for url in [*web, topic]:
        web[url] = (200, _html('New'))
    web[root] = (200, _html('Home').replace('</body>', '<a href="%s&sid=%032x">t</a></body>' % (topic, 99)))
    for _ in range(2):
        sw.run_cycle()
    assert len(_all('SELECT 1 FROM Changes')) == 1


def test_a_small_session_number_is_no_session_id():
    talks = {utils.normalize_url('https://c.example/talk?session_id=%d' % n, 'c.example') for n in (1, 2, 3)}
    assert len(talks) == 3
    assert utils.normalize_url('https://c.example/a?session_id=' + 32 * 'a', 'c.example') == 'https://c.example/a'


def test_of_two_addresses_the_one_without_a_session_id_is_read(web):
    root = 'https://shop.example'
    web[root], web[root + '/item?id=1'] = (200, _html('Home')), (200, _html('New'))
    sw = crawler.SiteWatcher()
    site_id = sw.add_site(root)
    for url in (root + '/item?id=1&PHPSESSID=abc', root + '/item?id=1'):
        page_id = db.upsert_page(site_id, url, url)
        with db.writing() as conn:
            db._insert_version(conn.cursor(), site_id, page_id, '2026-12-01T00:00:00', 'Old', utils.hash_text('Old'), [])
    sw.run_cycle()
    assert _all('SELECT added_text FROM Changes') == [('New',)]


def test_changes_says_when_there_are_more(web, monkeypatch, capsys):
    root = 'https://many.example'
    sw = crawler.SiteWatcher()
    for text in ('Old', 'New'):
        web[root] = (200, _html(text + ''.join('<a href="/%d">x</a>' % n for n in range(4))))
        web.update({'%s/%d' % (root, n): (200, _html(text)) for n in range(4)})
        if text == 'Old':
            sw.add_site(root)
        sw.run_cycle()
    capsys.readouterr()
    _cli(monkeypatch, 'changes', '--limit', '4')
    out, err = capsys.readouterr()
    assert out.count('UTC  ') == 4 and 'the newest 4; --limit shows more' in err
    _cli(monkeypatch, 'changes', '--limit', '5')
    out, err = capsys.readouterr()
    assert out.count('UTC  ') == 5 and 'more' not in err


def test_last_crawl_is_said_to_be_utc(web, monkeypatch, capsys):
    from src.ui import app
    web['https://utc.example'] = (200, _html('Text'))
    sw = crawler.SiteWatcher()
    sw.add_site('https://utc.example')
    _cli(monkeypatch, 'status')
    assert 'last_crawled=never' in capsys.readouterr().out and b'crawled: never' in app.test_client().get('/').data
    sw.run_cycle()
    when = _all('SELECT last_crawled FROM Sites')[0][0] + ' UTC'
    _cli(monkeypatch, 'status')
    assert when in capsys.readouterr().out
    for page in ('/', '/site/1'):
        assert when.encode() in app.test_client().get(page).data
    behind_a_proxy = app.test_client().post('/site/1/edit', headers={'Origin': 'https://watch.example'}, data={})
    assert behind_a_proxy.status_code == 403 and b'proxy_set_header Host' in behind_a_proxy.data


@pytest.mark.parametrize('note_fits', [False, True])
def test_a_full_disk_is_said_by_run(web, monkeypatch, capsys, note_fits):
    page = 'https://full.example/a'
    web[page] = (200, _html('Old'))
    crawler.SiteWatcher().add_site(page, only_page=True)
    _cli(monkeypatch, 'run', '--once')
    web[page] = (200, _html('New'))
    capsys.readouterr()

    def full(*args, **kwargs):
        raise sqlite3.OperationalError('database or disk is full')
    with monkeypatch.context() as m:
        # A nearly full disk still takes the small note that the crawl failed.
        m.setattr(*((db, 'latest_page_version') if note_fits else (db, 'writing')), full)
        with pytest.raises(SystemExit, match='disk is full. Not everything was stored'):
            _cli(monkeypatch, 'run', '--once')
    out = capsys.readouterr().out
    assert 'completed' not in out
    _cli(monkeypatch, 'run', '--once')
    assert (out + capsys.readouterr().out).count('1 change,') == 1  # told once, now or then


def test_a_site_that_answers_only_so_many_requests_gets_all_its_pages_read(web, monkeypatch):
    root = 'https://strict.example'
    pages = [root + '/p%d' % i for i in range(9)]
    web[root] = (200, _html('Home') + ''.join('<a href="%s">p</a>' % p for p in pages))
    web.update({p: (200, _html('Old')) for p in pages})
    sw = crawler.SiteWatcher()
    sw.add_site(root)
    sw.run_cycle()
    web.update({p: (200, _html('New')) for p in pages})
    answer, left = crawler.http_get, [0]

    def limited(url, *args, **kwargs):
        left[0] -= 1
        return answer(url, *args, **kwargs) if left[0] >= 0 else (429, {}, '')
    monkeypatch.setattr(crawler, 'http_get', limited)
    for _ in range(4):
        left[0] = 5
        sw.run_cycle()
    assert _all("SELECT count(*) FROM PageVersions WHERE content_text='New'") == [(9,)]


def test_pages_that_are_always_refused_do_not_keep_the_others_from_being_read(web, monkeypatch):
    root = 'https://busy.example'
    pages = [root + '/a%d' % i for i in range(5)] + [root + '/b%d' % i for i in range(5)]
    web[root] = (200, _html('Home') + ''.join('<a href="%s">p</a>' % p for p in pages))
    web.update({p: (200, _html('Old')) for p in pages})
    sw = crawler.SiteWatcher()
    sw.add_site(root)
    sw.run_cycle()
    web.update({p: (200, _html('New')) for p in pages if '/b' in p})
    answer, clock = crawler.http_get, [0]

    def refused(url, *args, **kwargs):
        if '/a' not in url:
            return answer(url, *args, **kwargs)
        clock[0] += crawler.MAX_SITE_SECONDS / 3  # what waiting for it takes
        return 429, {}, ''
    monkeypatch.setattr(crawler, 'http_get', refused)
    monkeypatch.setattr(crawler.time, 'monotonic', lambda: clock[0])
    for _ in range(3):
        sw.run_cycle()
    assert _all("SELECT count(*) FROM PageVersions WHERE content_text='New'") == [(5,)]


def test_an_ignored_word_inside_a_line_may_come_and_go():
    new = [re.compile('NEW')]
    assert utils.drop_ignored('Oak table NEW £50', new) == utils.drop_ignored('Oak table £50', new) == 'Oak table £50'
    assert utils.drop_ignored('a NEW NEW b', new) == 'a b' and utils.drop_ignored('a  b NEW\tc', new) == 'a  b c'
    assert utils.drop_ignored('A\tB', new) != utils.drop_ignored('A B', new)  # nothing ignored here


def test_the_signed_time_is_when_the_text_was_read(web, monkeypatch):
    root = 'https://slow.example'
    web[root] = (200, _html('Home') + '<a href="/a">a</a>')
    web[root + '/a'] = (200, _html('A'))
    answer, clock = crawler.http_get, [datetime(2026, 1, 1)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].replace(tzinfo=tz)

    def slow(url, *args, **kwargs):
        clock[0] += timedelta(minutes=1)
        read[url] = clock[0].isoformat()
        return answer(url, *args, **kwargs)
    read = {}
    sw = crawler.SiteWatcher()
    sw.add_site(root)
    monkeypatch.setattr(crawler, 'datetime', Clock)
    monkeypatch.setattr(crawler, 'http_get', slow)
    sw.run_cycle()
    stored = _all('SELECT p.url, v.archived_at FROM PageVersions v JOIN Pages p ON p.id=v.page_id')
    assert len(stored) == 2 and all(read[url] == at for url, at in stored)


def test_a_selector_without_a_match_points_to_the_browser(web):
    web['https://shop.example/lamp'] = (200, _html('Lamp'))
    site_id = crawler.SiteWatcher().add_site('https://shop.example/lamp', only_page=True, css_selector='#price')
    crawler.SiteWatcher().run_cycle()
    body = app.test_client().get('/site/%d' % site_id).get_data(as_text=True)
    assert 'Load this site in a browser' in body and 'the CSS selector finds nothing there' in body


def test_a_link_with_spaces_around_it_is_the_page_it_names(web):
    root = 'https://typo.example'
    web[root] = (200, _html('Home') + '<a href=" /about ">a</a><a href="/team\n">t</a>')
    web[root + '/about'] = web[root + '/team'] = (200, _html('Us'))
    crawler.SiteWatcher().add_site(root)
    assert {url for url, in _all('SELECT url FROM Pages')} == {root, root + '/about', root + '/team'}


@pytest.mark.parametrize('typed, link, page', [
    ('https://proxy.example', 'https://proxy.example:443/a', 'https://proxy.example/a'),
    ('https://proxy.example:443', 'https://proxy.example/a', 'https://proxy.example/a'),
    ('http://proxy.example:80', 'http://proxy.example:80/a', 'http://proxy.example/a'),
    ('https://u:p@proxy.example:443', 'https://proxy.example/a', 'https://u:p@proxy.example/a'),
    ('https://u:p@proxy.example', 'http://proxy.example:80/a', 'https://u:p@proxy.example/a'),
    ('https://proxy.example', 'http://proxy.example:443/a', None)])  # nothing answers there
def test_links_may_name_the_usual_port(web, typed, link, page):
    home = typed.removesuffix(':443').removesuffix(':80')
    web[home] = (200, _html('Home') + '<a href="%s">a</a>' % link)
    if page:
        web[page] = (200, _html('A'))
    crawler.SiteWatcher().add_site(typed)
    crawler.SiteWatcher().run_cycle()
    assert dict(_all('SELECT url, status FROM Pages')) == {url: 'archived' for url in (home, page) if url}


def test_a_site_stored_with_its_port_keeps_it():
    html = '<a href="/a">a</a><a href="https://old.example:443/b">b</a>'
    assert set(crawler.homepage_links('https://old.example:443', {}, html)) == {'https://old.example:443/a', 'https://old.example:443/b'}
