import gzip

from src import crawler


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self.content = body if isinstance(body, bytes) else body.encode()


def _serve(monkeypatch, files):
    def fake_get(url, timeout=None, headers=None):
        return _Resp(200, files[url]) if url in files else _Resp(404, '')
    monkeypatch.setattr(crawler.requests, 'get', fake_get)


NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def test_sitemap_index_children_are_followed(monkeypatch):
    """The child sitemaps of a <sitemapindex> used to be stored as pages."""
    root = 'https://maps.example'
    _serve(monkeypatch, {
        root + '/sitemap.xml': '<sitemapindex %s><sitemap><loc>%s/pages.xml</loc></sitemap>'
                               '<sitemap><loc>https://other.example/x.xml</loc></sitemap></sitemapindex>' % (NS, root),
        root + '/pages.xml': '<urlset %s><url><loc>%s/a</loc></url><url><loc>%s/b</loc></url></urlset>' % (NS, root, root),
    })
    assert sorted(crawler.parse_sitemap_urls(root)) == [root + '/a', root + '/b']


def test_plain_urlset_still_works(monkeypatch):
    root = 'https://flat.example'
    _serve(monkeypatch, {root + '/sitemap.xml': '<urlset %s><url><loc>%s/</loc></url></urlset>' % (NS, root)})
    assert crawler.parse_sitemap_urls(root) == [root + '/']


def test_sitemap_caps(monkeypatch):
    root = 'https://big.example'
    files = {root + '/sitemap.xml': '<sitemapindex %s>%s</sitemapindex>' % (
        NS, ''.join('<sitemap><loc>%s/s%d.xml</loc></sitemap>' % (root, i) for i in range(100)))}
    for i in range(100):
        files['%s/s%d.xml' % (root, i)] = '<urlset %s>%s</urlset>' % (
            NS, ''.join('<url><loc>%s/p%d-%d</loc></url>' % (root, i, j) for j in range(40)))
    fetched = []
    def fake_get(url, timeout=None, headers=None):
        fetched.append(url)
        return _Resp(200, files[url]) if url in files else _Resp(404, '')
    monkeypatch.setattr(crawler.requests, 'get', fake_get)
    urls = crawler.parse_sitemap_urls(root)
    assert len(urls) == crawler.MAX_SITEMAP_URLS
    assert len(fetched) <= crawler.MAX_SITEMAPS


def test_one_broken_url_does_not_lose_the_others(monkeypatch):
    _serve(monkeypatch, {'https://ex.com/sitemap.xml':
                         '<urlset><url><loc>http://[bad</loc></url><url><loc>https://ex.com/a</loc></url></urlset>'})
    assert crawler.parse_sitemap_urls('https://ex.com') == ['https://ex.com/a']
    html = '<a href="http://[bad">x</a><a href="/ok">y</a>'
    assert crawler.extract_internal_links(html, 'https://ex.com', 'ex.com') == ['https://ex.com/ok']


def test_gzipped_sitemap_is_unpacked_up_to_a_cap(monkeypatch):
    """A sitemap.xml.gz used to give no pages, without a word."""
    root = 'https://gz.example'
    body = '<urlset><url><loc>%s/a</loc></url>%s<url><loc>%s/z</loc></url></urlset>' % (root, ' ' * 5000, root)
    _serve(monkeypatch, {
        root + '/sitemap.xml': '<sitemapindex><sitemap><loc>%s/s.xml.gz</loc></sitemap></sitemapindex>' % root,
        root + '/s.xml.gz': gzip.compress(body.encode()),
    })
    assert crawler.parse_sitemap_urls(root) == [root + '/a', root + '/z']
    monkeypatch.setattr(crawler, 'MAX_SITEMAP_BYTES', 1000)
    assert crawler.parse_sitemap_urls(root) == [root + '/a']


def test_sitemaps_named_in_robots_txt_are_read(monkeypatch):
    root = 'https://robots.example'
    _serve(monkeypatch, {root + '/maps/pages.xml': '<urlset><url><loc>%s/a</loc></url></urlset>' % root,
                         'https://other.example/s.xml': '<urlset><url><loc>%s/b</loc></url></urlset>' % root})
    robots = 'User-agent: *\nsitemap: %s/maps/pages.xml\nSitemap: https://other.example/s.xml\nSitemap: http://[bad' % root
    assert crawler.parse_sitemap_urls(root, robots) == [root + '/a']


def test_pictures_in_a_sitemap_are_not_pages(monkeypatch):
    root = 'https://pics.example'
    _serve(monkeypatch, {root + '/sitemap.xml':
                         '<urlset %s xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"><url><loc>%s/a</loc>'
                         '<image:image><image:loc>%s/a.jpg</image:loc></image:image></url></urlset>' % (NS, root, root)})
    assert crawler.parse_sitemap_urls(root) == [root + '/a']
