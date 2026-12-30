import gzip

from src import crawler


def _serve(monkeypatch, files):
    """files: url -> body. Returns the list of URLs that get asked for."""
    fetched = []

    def fake_get_file(url, user_agent, limit):
        fetched.append(url)
        body = files.get(url, '')
        return 200 if url in files else 404, body if isinstance(body, bytes) else body.encode()
    monkeypatch.setattr(crawler, 'get_file', fake_get_file)
    return fetched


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
    fetched = _serve(monkeypatch, files)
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
                         root + '/more.xml': '<urlset><url><loc>%s/c</loc></url></urlset>' % root,
                         'https://other.example/s.xml': '<urlset><url><loc>%s/b</loc></url></urlset>' % root})
    robots = 'User-agent: *\nsitemap: %s/maps/pages.xml\nSitemap: https://other.example/s.xml\nSitemap: http://[bad\nSitemap: %s/more.xml # the rest' % (root, root)
    assert crawler.parse_sitemap_urls(root, robots) == [root + '/a', root + '/c']


def test_pictures_in_a_sitemap_are_not_pages(monkeypatch):
    root = 'https://pics.example'
    _serve(monkeypatch, {root + '/sitemap.xml':
                         '<urlset %s xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"><url><loc>%s/a</loc>'
                         '<image:image><image:loc>%s/a.jpg</image:loc></image:image></url></urlset>' % (NS, root, root)})
    assert crawler.parse_sitemap_urls(root) == [root + '/a']


def test_which_address_of_a_page_is_kept():
    root = 'http://t.example'
    urls = {'https://t.example/', root, root + '/a', 'https://t.example/a'}
    assert list(crawler.pages_to_watch(root, urls)) == [root, root + '/a', 'https://t.example/', 'https://t.example/a']
    root = 'https://www.t.example'
    assert list(crawler.pages_to_watch(root, set())) == []
    assert set(crawler.pages_to_watch(root, {root, 'http://t.example/a', 'http://other.t.example/b'})) == {
        root, 'https://t.example/a', 'http://other.t.example/b'}


def test_links_that_only_look_like_the_site():
    html = ''.join('<a href="%s">x</a>' % h for h in (
        r'file://localhost\..\.t.example/../../etc/passwd', r'http://127.0.0.1:80\.t.example/../../status',
        'ftp://t.example/a', 'javascript:alert(1)', '/ok', 'http://sub.t.example/ok'))
    assert set(crawler.extract_internal_links(html, 'http://t.example', 't.example')) == {
        'http://t.example/ok', 'http://sub.t.example/ok'}


def test_a_subdomain_inside_this_network_is_not_read(monkeypatch):
    monkeypatch.setattr(crawler, 'is_private', lambda url: '//in.' in url or '//home.' in url)
    fetched = _serve(monkeypatch, {})
    crawler.parse_sitemap_urls('https://t.example', 'Sitemap: https://in.t.example/s.xml')
    assert not any('//in.' in url for url in fetched)
    assert crawler.leads_inside('https://t.example', 'https://in.t.example/')
    assert not crawler.leads_inside('https://home.example', 'https://in.home.example/')  # a private site may


def test_robots_txt_may_name_the_sitemap_with_the_usual_port(monkeypatch):
    _serve(monkeypatch, {'https://proxy.example/pages.xml': '<urlset %s><url><loc>https://proxy.example:443/a</loc></url></urlset>' % NS})
    assert crawler.parse_sitemap_urls('https://proxy.example', 'Sitemap: https://proxy.example:443/pages.xml') == ['https://proxy.example/a']
