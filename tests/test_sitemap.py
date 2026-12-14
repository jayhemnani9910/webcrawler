from src import crawler


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self.content = body.encode()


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
