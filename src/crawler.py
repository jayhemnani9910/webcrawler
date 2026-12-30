import io
import re
import sqlite3
import requests
from urllib3.exceptions import ProtocolError
import logging
import zlib
from urllib.parse import urlparse, urljoin, urldefrag
from bs4 import BeautifulSoup
from lxml import etree
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from contextlib import contextmanager
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from . import utils
from . import db
from .archivebox_interface import archive_url, archivebox_available
from .http_client import FAILURE, FINAL_URL, TooSlow, get as http_get, get_file, is_private, within
from . import browser, crypto_asym, envelope, robots

USER_AGENT = 'LocalSiteWatcher/1.0 (+https://example.org)'

# The longest Crawl-delay honoured from robots.txt, same cap as the edit form.
MAX_CRAWL_DELAY = 3600

# Where a page behind a login redirects to: /login, /wp-login.php, /users/sign_in.
LOGIN_PATH = re.compile(r'/(wp-)?(log|sign)[-_]?(in|up)(?=[./]|$)', re.I)

# The longest one site may take per cycle. Sites are crawled one after another,
# so a site with many pages and a long Crawl-delay kept all the others waiting
# for days. The next cycle goes on with the pages checked longest ago.
MAX_SITE_SECONDS = 1800

# How much of a robots.txt is read; RFC 9309 asks for at least 500 KB.
MAX_ROBOTS_BYTES = 1_000_000


def fetch_robots(root_url, user_agent=USER_AGENT):
    """robots.txt text; '' when there are no rules; None when it could not be
    fetched at all (network error), so a caller can keep the rules it has."""
    try:
        status, body = get_file(urljoin(root_url, '/robots.txt'), user_agent, MAX_ROBOTS_BYTES)
        # Same rules as RobotFileParser.read(): 401/403 mean stay out, any other
        # failure means no rules. An error page's body is not a robots.txt.
        if status in (401, 403):
            return 'User-agent: *\nDisallow: /'
        if status in (0, 429) or status >= 500:
            # The server is busy or broken, not saying "no rules". Returning ''
            # here made a crawl overwrite the saved rules with allow-all.
            return None
        if status != 200:
            return ''
        return body.decode('utf-8-sig', 'replace')  # always UTF-8, says RFC 9309
    except Exception:
        return None


def robots_crawl_delay(parser, user_agent):
    """Crawl-delay from the robots.txt group that applies to user_agent (or '*'),
    capped at MAX_CRAWL_DELAY; None when there is none."""
    try:
        delay = parser.crawl_delay(user_agent)
    except Exception:
        return None
    return min(int(delay), MAX_CRAWL_DELAY) if delay else None

# Caps for sitemap discovery. A sitemap index can list thousands of child
# sitemaps, and every URL found is crawled again every cycle.
MAX_SITEMAPS = 20
MAX_SITEMAP_URLS = 500
# How much of a sitemap is read, after unpacking.
MAX_SITEMAP_BYTES = 10_000_000


def sitemap_locs(content):
    """(name of the tag around it, address) of every <loc>, without <image:loc>: pictures
    took up most of the 500 pages. Read piece by piece: as a whole tree, 400 KB of
    namespaces filled 3 GB of memory."""
    found = []
    unclosed = rb'<!\[CDATA\[(?:.*?\]\]>|.*)|<!--(?:.*?-->|.*)|(<)[^<>]*(?=<)'
    if sum(1 for m in re.finditer(unclosed, content.replace(b'\0', b''), re.DOTALL) if m[1]) > 1000:
        return found  # tags that never close, not xml: 240 KB of "x<" took 5 s, 5 MB for ever
    for _, tag in etree.iterparse(io.BytesIO(content.strip()), events=('end',), recover=True, resolve_entities=False, no_network=True):
        parent = tag.getparent()
        name, around = (re.split('[}:]', t.tag)[-1] if t is not None and isinstance(t.tag, str) else '' for t in (tag, parent))
        if name == 'loc' and around in ('url', 'sitemap'):
            found.append((around, (tag.text or '').strip()))
        elif name in ('url', 'sitemap'):
            tag.clear()
            while tag.getprevious() is not None:
                del parent[0]
    return found


def parse_sitemap_urls(root_url, robots_txt='', user_agent=USER_AGENT):
    """Page URLs from the sitemaps robots.txt names, /sitemap.xml and /sitemap_index.xml.

    A <sitemapindex> lists other sitemaps, not pages; those are fetched in
    turn (same site only, at most MAX_SITEMAPS fetches in all) instead of
    being stored as pages. At most MAX_SITEMAP_URLS page URLs are returned.
    """
    root_netloc = urlparse(root_url).netloc
    queue = []
    for line in (robots_txt or '').splitlines():
        name, _, value = line.partition(' #')[0].partition(':')
        try:
            url = utils.without_usual_port(value.strip(), root_netloc)
            if name.strip().lower() == 'sitemap' and utils.is_site_url(url, root_netloc):
                queue.append(url)
        except ValueError:
            continue
    queue += [urljoin(root_url, c) for c in ('/sitemap.xml', '/sitemap_index.xml')]
    seen = set()
    found = []
    while queue and len(seen) < MAX_SITEMAPS and len(found) < MAX_SITEMAP_URLS:
        url = with_login(root_url, queue.pop(0))
        if url in seen:
            continue
        seen.add(url)
        if leads_inside(root_url, url):
            continue
        try:
            status, content = get_file(url, user_agent, MAX_SITEMAP_BYTES)
            if status != 200:
                continue
            if content[:2] == b'\x1f\x8b':  # sitemap.xml.gz, sent as a file
                content = zlib.decompressobj(31).decompress(content, MAX_SITEMAP_BYTES)
            locs = sitemap_locs(content)
        except Exception:
            continue
        is_index = any(parent == 'sitemap' for parent, _ in locs)
        for _, u in locs:
            try:
                u = utils.without_usual_port(u or '', root_netloc)
                if not u or not utils.is_site_url(u, root_netloc):
                    continue
            except ValueError:
                continue  # not a URL; it used to end the whole crawl
            if is_index:
                queue.append(u)
            elif u not in found:
                found.append(u)
                if len(found) >= MAX_SITEMAP_URLS:
                    logger.warning('Sitemaps list more than %s pages; the rest are skipped', MAX_SITEMAP_URLS)
                    break
    return found

def leads_inside(root, url):
    """True when a public site names one of its subdomains that is an address in this
    network: a hostile one can point there to have what answers stored as a page."""
    return urlparse(url).hostname != urlparse(root).hostname and is_private(url) and not is_private(root)


def with_login(root, url):
    """url with the login the site was added with, http://user:password@host, when it is
    on that very host: a site's own links and sitemap do not repeat it. Not from https://
    to http://, where it could be read on the way."""
    r, u = urlparse(root), urlparse(url)
    login, at, host = r.netloc.rpartition('@')
    if not at or '@' in u.netloc or utils.site_host(u.netloc) != utils.site_host(host) or (r.scheme, u.scheme) == ('https', 'http'):
        return url
    return u._replace(netloc=login + at + u.netloc).geturl()


def pages_to_watch(root, urls):
    """The URLs found on a site, always in the same order, the root and its scheme first:
    of two addresses for one page (http and https) the first is kept. On an https:// site
    its own http:// links, from an old sitemap say, become https://."""
    scheme, host = urlparse(root).scheme, utils.site_host(urlparse(root).netloc)
    for u in sorted(urls, key=lambda u: (u != root, not u.startswith(scheme + ':'), u)):
        if root.startswith('https://') and u.startswith('http://') and utils.site_host(urlparse(u).netloc) == host:
            u = 'https' + u[4:]
        yield with_login(root, u)


def homepage_links(root, resp_headers, html):
    """Links on a site's homepage. They start from where it redirected to, unless
    that is another domain: its links would all count as off-site."""
    root_netloc = urlparse(root).netloc
    base = utils.without_usual_port(resp_headers.get(FINAL_URL) or root, root_netloc)
    return extract_internal_links(html, base if utils.is_same_site(urlparse(base).netloc, root_netloc) else root, root_netloc, limit=30)


ACTION_LINK = re.compile(r'(^|&)(add-to-cart|add_to_wishlist|remove_item|_wpnonce|replytocom)=', re.I)


def extract_internal_links(html, base_url, root_netloc, limit=50):
    soup = BeautifulSoup(html, 'lxml')
    base_url = utils.link_base(soup, base_url)
    links = set()
    for a in soup.find_all('a', href=True):
        href = a['href'].strip()
        if href.startswith('mailto:') or href.startswith('tel:'):
            continue
        # Without the #part: twenty links into one page are one page.
        try:
            full = utils.without_usual_port(urldefrag(urljoin(base_url, href)).url, root_netloc)
            p = urlparse(full)
        except ValueError:
            continue  # "http://[x": one broken link used to lose all the others
        if not utils.is_site_url(full, root_netloc):
            continue
        # very basic deny rules. Whole names: /administration is a page like any other.
        if re.search(r'/(login|admin|signup|search)([./]|$)', p.path, re.I):
            continue
        # "Add to cart" and the like: no pages, and in a browser they did fill the cart.
        if ACTION_LINK.search(p.query):
            continue
        # drop long query strings
        if len(p.query) > 200:
            continue
        links.add(full)
        if len(links) >= limit:
            break
    return list(links)

logger = logging.getLogger(__name__)


# Set while a crawl cycle knows the webhook does not answer, so that it costs the
# cycle one timeout and not one per change.
_webhook_down = False
MAX_WEBHOOK_FAILURES = 5
MAX_WEBHOOK_SECONDS = 30
MAX_QUEUE_SECONDS = 300
LATE = 'late'


def _post_webhook(change, patience=10):
    """POST change as JSON to WPS_WEBHOOK_URL. True when it is done with, False
    when it should be sent again, None when nothing can be sent right now, LATE when
    it was sent but not answered within patience seconds."""
    url = os.environ['WPS_WEBHOOK_URL']
    # Only the host goes in the log: webhook URLs often carry a secret token.
    try:
        host = urlparse(url).hostname
    except ValueError:
        logger.warning('WPS_WEBHOOK_URL is not a web address, nothing is sent')
        return None
    try:
        # Only the status counts. An answer that never ended held up the crawl.
        r = within(MAX_WEBHOOK_SECONDS, lambda: requests.post(url, json=change, timeout=(10, patience), stream=True))
        r.close()
        if getattr(r, 'history', None) and r.request.method != 'POST' and (
                r.history[0].status_code == 301 or urlparse(r.url).path.rstrip('/') == urlparse(url).path.rstrip('/')):
            # The hook has moved (https://, a slash at the end), and the redirect made
            # the POST a GET: the change was lost. A 302 or 303 to some other page
            # is how a few hooks answer after taking it.
            logger.warning('Webhook %s redirects to %s; set WPS_WEBHOOK_URL to its final address',
                           host, urlparse(r.url).scheme + '://' + urlparse(r.url).netloc.rpartition('@')[2])
            return None
        if getattr(r, 'history', None) and LOGIN_PATH.search(urlparse(r.url).path):
            logger.warning('Webhook %s redirects to a login form, nothing arrives there', host)
            return None
        if r.status_code < 400:
            return True
        logger.warning('Webhook %s answered %s for %s', host, r.status_code, change['page_url'])
        # 400, 413 and 422 refuse this body, and will every time. Sent again and
        # again it held up all the changes behind it.
        return True if r.status_code in (400, 413, 422) else None if r.status_code == 429 else False
    except Exception as e:
        logger.warning('Webhook %s failed for %s: %s', host, change['page_url'], type(e).__name__)
        if isinstance(e, (requests.ReadTimeout, TooSlow)):
            return LATE
        if isinstance(e, requests.ConnectionError) and e.args and isinstance(e.args[0], ProtocolError):
            # It took the event and hung up, a crash in its code say: a refusal of this
            # one. As "down" the event stayed first and held up all the others for good.
            return False
    return None


def notify_change(change):
    """Send a detected change to WPS_WEBHOOK_URL, if set. One that is down or slow
    never fails the crawl; what it missed waits in a queue for the next cycle."""
    global _webhook_down
    if not os.environ.get('WPS_WEBHOOK_URL'):
        return
    # Queued already, together with the change itself: a crash or a locked database
    # between the two lost the event for good.
    queued = db.queued_webhook_id(change)
    done = None if _webhook_down else _post_webhook(change)
    _webhook_down = done in (None, LATE)
    if done is True and queued:
        db.drop_queued_webhook(queued, json.dumps(change))
    elif done is not True and not queued:
        db.queue_webhook(change)


def send_queued_webhooks():
    """Deliver what the webhook missed, oldest first, until it does not answer, fails
    MAX_WEBHOOK_FAILURES times in a row or has held up the crawl for MAX_QUEUE_SECONDS."""
    global _webhook_down
    _webhook_down = False
    if not os.environ.get('WPS_WEBHOOK_URL'):
        return
    failures = 0
    start = time.monotonic()
    for row in db.queued_webhooks():
        if time.monotonic() - start > MAX_QUEUE_SECONDS:
            break
        # Nothing else waits for these: a hook that needs 15 s gets them.
        done = _post_webhook(json.loads(row['body']), patience=MAX_WEBHOOK_SECONDS - 1)
        failures = 0 if done is True else failures + 1
        if done in (False, LATE):
            # Behind the others, or a few that are always refused would hold up the rest.
            db.move_queued_webhook_last(row['id'])
        if done in (None, LATE) or failures >= MAX_WEBHOOK_FAILURES:
            _webhook_down = True
            break
        if done is True:
            db.drop_queued_webhook(row['id'], row['body'])


def is_text_page(content_type):
    """True for HTML and plain text responses, the ones worth versioning."""
    return 'html' in content_type or content_type.startswith('text/plain')


def crawl_status(counts):
    """'ok' when no page failed, 'partial' when some were read and some failed,
    'error' when none could be read, 'blocked' when robots.txt disallows them all.

    A page that is gone (404) or has no text is not a failed fetch: one dead link
    used to leave a site 'partial' for good. It only matters if nothing was read."""
    if counts['fetched']:
        return 'partial' if counts['failed'] else 'ok'
    if counts['failed'] or counts.get('unreadable'):
        return 'error'
    return 'blocked' if counts.get('blocked') else 'ok'


@contextmanager
def crawl_lock():
    """Yields True while this process holds the crawl lock, False when another
    one does. The system drops the lock when its holder dies."""
    if fcntl is None:
        yield True
        return
    with open(str(db.DB_PATH) + '.crawl-lock', 'w') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


class SiteWatcher:
    def __init__(self):
        db.init_db()
        # track last request time per host to respect crawl-delay
        self._last_request_time = {}
        self.changed = []  # the pages this cycle stored a change of
        self.not_stored = None  # the error when the database took nothing more in this cycle, a full disk say

    def _get_site_user_agent(self, site_id):
        conn = db.get_conn()
        cur = conn.cursor()
        row = cur.execute('SELECT user_agent FROM Sites WHERE id=?', (site_id,)).fetchone()
        conn.close()
        return row['user_agent'] if row and row['user_agent'] else None

    def add_site(self, url, user_agent=None, only_page=False, css_selector=None, use_browser=False):
        """Start watching a site, or with only_page just that one page. Raises
        ValueError when url is not a web address, css_selector not a selector
        or user_agent not fit for a header."""
        user_agent = utils.check_user_agent(user_agent)
        css_selector = utils.check_selector(css_selector)
        typed, url = url, utils.without_usual_port(utils.clean_site_url(url))
        root = utils.normalize_root(url)
        # What the person adding it should know; the command line prints these.
        self.notes = []
        if typed.partition('#')[2].startswith(('/', '!')):
            self.notes.append('the part of the address after # is not used; this watches %s' % url)
        conn = db.get_conn()
        before = {r['id']: r for r in conn.execute('SELECT * FROM Sites').fetchall()}
        conn.close()
        site_id = db.add_site(url, root, user_agent=user_agent, discover=not only_page, css_selector=css_selector, use_browser=use_browser,
                              replace='://' in typed)  # a bare name says nothing about http or https
        old = before.get(site_id)
        if old and css_selector and old['css_selector'] and old['css_selector'] != css_selector:
            note = 'it was already watched with the selector %s; that is now %s' % (old['css_selector'], css_selector)
            parts = [[part.strip() for part in s.split(',')] for s in (old['css_selector'], css_selector)]
            if not set(parts[0]) & set(parts[1]):
                note += '. To watch both, use "%s, %s"' % (old['css_selector'], css_selector)
            self.notes.append(note)
        elif old and not css_selector and old['css_selector']:
            self.notes.append('it keeps its selector %s; empty that on its edit page to watch all of it' % old['css_selector'])
        conn = db.get_conn()
        site = conn.execute('SELECT * FROM Sites WHERE id=?', (site_id,)).fetchone()
        conn.close()
        name = db.site_name(site)
        if old and urlparse(name).scheme != urlparse(root).scheme:
            self.notes.append('it was already watched as %s and stays so' % name)
        if old and not old['active']:
            self.notes.append('it is turned off; turn it on again on its edit page')
        logger.info('Added site %s as id=%s', url if only_page else root, site_id)
        if only_page:
            db.upsert_page(site_id, url, utils.normalize_url(url, urlparse(root).netloc))
            return site_id
        # Already watched under its other name (with or without www.)? Keep to that
        # one: pages are stored under it, and a second name stored them all twice.
        root = site['normalized_root']
        host = utils.site_host(urlparse(root).netloc)
        # initial discovery
        # fetch robots.txt and homepage and extract a few internal links
        crawl_delay = 1
        robots_txt = ''
        parser = None
        ua = self._get_site_user_agent(site_id) or USER_AGENT
        try:
            robots_txt = fetch_robots(root, ua) or ''
            parser = robots.Rules(robots_txt)
            # Only the group for our agent counts; the old line scan took the
            # last Crawl-delay in the file, whichever bot it was meant for.
            crawl_delay = robots_crawl_delay(parser, ua) or 1
        except Exception:
            parser = None
        # The page typed too: https://host/docs/ may not be linked from the homepage.
        candidates = {root, url, *parse_sitemap_urls(root, robots_txt, ua)}
        # update DB with robots
        with db.writing() as conn:
            # Not the delay: every crawl reads it from robots.txt, and Sites.crawl_delay
            # is the owner's own setting, which adding the site again used to reset.
            conn.execute("UPDATE Sites SET robots_txt=? WHERE id=?", (robots_txt, site_id))
        try:
            self._maybe_sleep(host, crawl_delay)
            # choose user agent: site-specific override or default
            ua = site_id and self._get_site_user_agent(site_id) or USER_AGENT
            logger.info('Fetching homepage %s with UA=%s', root, ua)
            status, resp_headers, body = http_get(root, headers={'User-Agent': ua}, retries=2)
            self._last_request_time[host] = time.time()
            if status == 200 and body:
                links = homepage_links(root, resp_headers, body)
                candidates.update(links)
            else:
                self.notes.append('its homepage could not be read now (%s); every crawl tries again' % (
                    'answer %s' % status if status else 'no answer'))
        except Exception as e:
            logger.exception('Error fetching homepage %s: %s', root, e)
        for u in pages_to_watch(root, candidates):
            norm = utils.normalize_url(u, urlparse(root).netloc)
            db.upsert_page(site_id, u, norm)
        for u in pages_to_watch(root, [url]):
            typed_page = db.upsert_page(site_id, u, utils.normalize_url(u, urlparse(root).netloc))
        with db.writing() as conn:
            conn.execute('UPDATE Pages SET typed=1 WHERE id=?', (typed_page,))
        return site_id

    def crawl_site(self, site_row):
        """Crawl one site, in a browser when the site is set to. See _crawl_pages."""
        ua = site_row['user_agent'] or USER_AGENT
        if not site_row['use_browser']:
            return self._crawl_pages(site_row, lambda url, **kw: http_get(url, headers={'User-Agent': ua}, retries=2, **kw))
        try:
            with browser.Browser(ua) as b:
                # No conditional request: the page's HTML can be the same while the
                # data its scripts load is not.
                return self._crawl_pages(site_row, lambda url, **kw: b.get(url))
        except browser.BrowserMissing as e:
            logger.error('Site id=%s needs a browser: %s', site_row['id'], e)
            conn = db.get_conn()
            pages = conn.execute('SELECT id FROM Pages WHERE site_id=?', (site_row['id'],)).fetchall()
            conn.close()
            for page in pages:
                db.set_page_status(page['id'], 'failed (%s)' % e)
            return {'fetched': 0, 'failed': len(pages) or 1}

    def _crawl_pages(self, site_row, fetch):
        """Crawl one site. Returns page counts: 'fetched' (read, changed or not),
        'failed' (no usable answer), 'unreadable' (gone, no text on it, or not a web page) and
        'blocked' (disallowed by robots.txt)."""
        counts = {'fetched': 0, 'failed': 0, 'unreadable': 0, 'blocked': 0}
        root = site_row['normalized_root']
        host = utils.site_host(urlparse(root).netloc)
        site_id = site_row['id']
        # load robots and crawl_delay
        robots_txt = site_row['robots_txt'] or ''
        crawl_delay = min(site_row['crawl_delay'] or 1, MAX_CRAWL_DELAY)
        parser = None
        try:
            # Fetch robots.txt again every crawl: rules saved at add-site went
            # stale, and an empty saved copy made the old parser fetch
            # it with no timeout. Keep the saved copy if the site is unreachable.
            ua = site_row['user_agent'] or USER_AGENT
            fresh = fetch_robots(root, ua)
            if fresh is not None and fresh != robots_txt:
                robots_txt = fresh
                with db.writing() as conn:
                    conn.execute('UPDATE Sites SET robots_txt=? WHERE id=?', (robots_txt, site_id))
            parser = robots.Rules(robots_txt)
            # The site's own delay (edit form) stays the floor.
            crawl_delay = max(crawl_delay, robots_crawl_delay(parser, ua) or 0)
        except Exception:
            parser = None
        try:
            ignore = utils.compile_ignore_patterns(site_row['ignore_patterns'])
        except ValueError as e:
            # The edit form refuses these; one can still be written to the database by hand.
            logger.warning('Ignore patterns of site id=%s are not used: %s', site_id, e)
            ignore = []
        # refresh candidate list; a site added with --only-page has just that page
        started = time.monotonic()
        candidates = set()
        home = None
        if site_row['discover']:
            ua = site_row['user_agent'] or USER_AGENT
            candidates = {root, *parse_sitemap_urls(root, robots_txt, ua)}
            if utils.is_site_url(site_row['root_url'] or '', urlparse(root).netloc):
                candidates.add(site_row['root_url'])  # the page typed at add-site: older versions did not read it
            try:
                # A disallowed homepage only hides its links; other pages may be allowed.
                if self._allowed(parser, ua, root):
                    self._maybe_sleep(host, crawl_delay)
                    home = status, resp_headers, body = fetch(root)
                    home_read_at = _now()
                    self._last_request_time[host] = time.time()
                    if status == 200 and body:
                        candidates.update(homepage_links(root, resp_headers, body))
            except Exception:
                logger.exception('Reading links from %s failed', root)
        # upsert pages
        if not self._settings_now(site_row):
            return counts
        found, listed = set(), set()
        for u in pages_to_watch(root, candidates):
            norm = utils.normalize_url(u, urlparse(root).netloc)
            found.add(db.upsert_page(site_id, u, norm))
            listed.add(u)
        # archive pending or previously archived pages
        conn = db.get_conn()
        cur = conn.cursor()
        rows = cur.execute("SELECT * FROM Pages WHERE site_id=? ORDER BY last_checked IS NOT NULL, last_checked, id", (site_id,)).fetchall()
        conn.close()
        rows = self._without_twins(rows, root)
        root_norm = utils.normalize_url(root, urlparse(root).netloc)
        if home:
            # Read above already, so compared now: on a site too big for one crawl its
            # turn came once in days, and what stood there in between was lost.
            rows.sort(key=lambda row: row['normalized_url'] != root_norm)
        begun = datetime.now(timezone.utc).replace(tzinfo=None)
        archive_failures = 0
        site_delay = crawl_delay
        rules = {None: (parser, site_delay)}
        for n, row in enumerate(rows):
            # At least one page besides the homepage, or the others never had a turn.
            if n > bool(home) and time.monotonic() - started > MAX_SITE_SECONDS:
                logger.warning('Stopped site id=%s after %s of %s pages (over %s minutes); the next cycle goes on from there',
                               site_id, n, len(rows), MAX_SITE_SECONDS // 60)
                break
            page_id = row['id']
            url = row['url']
            if not self._settings_now(site_row, row):
                logger.info('Site id=%s was removed during its crawl', site_id)
                break
            self._current_page = page_id
            last_ver = db.latest_page_version(page_id)
            if not utils.is_site_url(url, urlparse(root).netloc) or leads_inside(root, url):
                counts['unreadable'] += 1
                db.set_page_status(page_id, 'not read (leads into this network)')
                continue
            # check robots for this specific url; help.example.com has rules of its own
            ua = site_row['user_agent'] or USER_AGENT
            origin = '%s://%s' % urlparse(url)[:2]
            if utils.site_host(urlparse(url).netloc) == host:
                origin = None  # the site itself
            if origin not in rules:
                text = fetch_robots(origin, ua)
                other = None if text is None else robots.Rules(text)
                rules[origin] = other, max(site_delay, other and robots_crawl_delay(other, ua) or 0)
            page_rules, crawl_delay = rules[origin]
            if origin and page_rules is None:
                # Busy or broken, which is not "no rules".
                counts['failed'] += 1
                db.set_page_status(page_id, 'failed (robots.txt could not be read)')
                continue
            if not self._allowed(page_rules, ua, url):
                counts['blocked'] += 1
                db.set_page_status(page_id, 'blocked by robots.txt')
                continue
            # call ArchiveBox. Every request to the site waits out its crawl delay,
            # not only the homepage one. Without ArchiveBox no request is made
            # here, so neither wait nor reset the clock, or the live fetch below
            # waits a second full delay for nothing.
            # Not an address with a login: ArchiveBox hands its addresses on to archive.org.
            if archive_failures < 2 and '@' not in urlparse(url).netloc and archivebox_available():
                self._maybe_sleep(host, crawl_delay)
                meta = {}
                try:
                    meta = archive_url(url)
                except Exception as e:
                    logger.exception('archive_url failed for %s: %s', url, e)
                # A broken or hung ArchiveBox took up to 20 minutes per page: after two
                # failures in a row the rest of this site goes without.
                archive_failures = 0 if meta else archive_failures + 1
                self._last_request_time[host] = time.time()
            # The text is always the live page's: a snapshot does not say that the page
            # is gone or redirects.
            validators = None
            plain = False
            final_url = url
            # Conditional GET with the validators the server gave last time.
            # Sending our own archived_at as If-Modified-Since let a server whose
            # file time is older than our clock answer 304 for changed content.
            # Only once a version exists: without one there is nothing to compare.
            etag = row['etag'] if last_ver else None
            lm = row['last_modified'] if last_ver else None
            if home and row['normalized_url'] == root_norm:
                # Already read above, for its links.
                status, resp_headers, body = home
                archived_at = home_read_at
            else:
                self._maybe_sleep(host, crawl_delay)
                status, resp_headers, body = fetch(url, etag=etag, last_modified=lm)
                if status == 304 and last_ver and last_ver['read_from'] is not None and (
                        self._read_from(site_row, url, resp_headers) != last_ver['read_from']):
                    # It leads to another page than last time, which may well use the same ETag.
                    self._last_request_time[host] = time.time()
                    self._maybe_sleep(host, crawl_delay)
                    status, resp_headers, body = fetch(url)
                # /about and /about/ are one page. When the address stored for it is gone, or
                # leads elsewhere, the other is read: after a rebuild the page was lost for
                # good. The stored one stays, it is signed. For a page known to be gone only
                # if the site lists the other, or each dead page cost two requests for ever.
                p = urlparse(url)
                other = p._replace(path=p.path[:-1] if p.path.endswith('/') else p.path + '/').geturl()
                if p.path not in ('', '/') and (other in listed or not self._is_gone(row)) and self._allowed(page_rules, ua, other) and (
                        status in (404, 410) or status in (200, 304) and self._is_elsewhere(site_row, row, last_ver, resp_headers.get(FINAL_URL) or url)):
                    self._last_request_time[host] = time.time()
                    self._maybe_sleep(host, crawl_delay)
                    answer = fetch(other)
                    kind = (answer[1].get('content-type') or 'text/html').lower()
                    if answer[0] in (0, 429) or answer[0] >= 500 or answer[0] == 200 and answer[2] and is_text_page(kind) and not self._is_elsewhere(
                            site_row, row, last_ver, answer[1].get(FINAL_URL) or other):
                        status, resp_headers, body = answer  # a failed one too: that is not "gone"
                # The signed time: not from before the wait, when nobody had seen this text.
                archived_at = _now()
                self._last_request_time[host] = time.time()
                if not self._settings_now(site_row, row):
                    break  # removed meanwhile; its ids may be another site's by now
            if status == 200:
                validators = (resp_headers.get('etag'), resp_headers.get('last-modified'))
            content_type = (resp_headers.get('content-type') or '').lower()
            if status == 200 and content_type and not is_text_page(content_type):
                # A linked PDF, image or zip: its bytes decoded as text are
                # not a page, and storing them made junk versions.
                logger.info('Skipping %s: content type %s is not a web page', url, content_type)
                counts['unreadable'] += 1
                db.set_page_status(page_id, 'not a web page')
                continue
            if status == 200 and body:
                html = body
                final_url = resp_headers.get(FINAL_URL) or url
                if self._is_elsewhere(site_row, row, last_ver, final_url):
                    counts['unreadable'] += 1
                    self._page_gone(row, last_ver, 'redirects to %s' % final_url, archived_at)
                    continue
                plain = content_type.startswith('text/plain')
            elif status == 304:
                # not modified
                if self._is_elsewhere(site_row, row, last_ver, resp_headers.get(FINAL_URL) or url):
                    counts['unreadable'] += 1
                    self._page_gone(row, last_ver, 'redirects to %s' % resp_headers[FINAL_URL], archived_at)
                    continue
                counts['fetched'] += 1
                if last_ver and last_ver['read_from'] is None:
                    db.set_read(last_ver['id'], last_ver['read_as'], self._read_from(site_row, url, resp_headers))
                db.mark_page_archived(page_id, archived_at)
                continue
            else:
                logger.info('Fetch failed for %s (status %s), skipping', url, status)
                if status in (404, 410):
                    counts['unreadable'] += 1
                    self._page_gone(row, last_ver, 'gone (%s)' % status, archived_at)
                    if not last_ver and site_row['discover'] and page_id not in found and not row['typed']:
                        # A dead link the site no longer has: nothing stored, nothing to watch.
                        db.forget_page(page_id)
                else:
                    counts['failed'] += 1
                    db.set_page_status(page_id, 'failed (%s)' % (
                        'empty or over 5 MB' if status == 200 else status or resp_headers.get(FAILURE, 'no answer')),
                        # Refused as one request too many: next time before the pages read in
                        # this crawl, or a strict site serves the same ones every time, but
                        # after those this crawl does not get to.
                        checked=(begun + timedelta(microseconds=n)).isoformat() if status == 429 else None)
                continue
            try:
                if site_row['css_selector']:
                    # Plain text has no elements: "Maintenance" is not the new price.
                    text = '' if plain else utils.extract_page_text(html, site_row['css_selector'])
                elif not site_row['whole_page']:
                    text = utils.extract_readable_text(html)
                elif plain:
                    text = '\n'.join(line.strip() for line in html.splitlines() if line.strip())
                else:
                    text = utils.extract_page_text(html)
            except Exception as e:
                logger.exception('Failed to extract readable text for %s: %s', url, e)
                counts['failed'] += 1
                db.set_page_status(page_id, 'failed (text extraction)')
                continue
            as_sent = text.replace('\0', '')  # the sqlite3 command, and a backup made with it, stop there
            text = utils.without_invisible(as_sent)
            if not text:
                # Mostly pages drawn by JavaScript. Stored as a version, one blank
                # answer looked like all the text being removed and then added again.
                logger.info('No text found on %s, nothing stored', url)
                counts['unreadable'] += 1
                db.set_page_status(page_id, 'no text in the watched part' if site_row['css_selector'] else 'no text')
                continue
            now = self._settings_now(site_row, row)
            if not now:
                break
            if now != self._settings(site_row):
                # Edited since: an ETag saved now would hide the new settings behind a 304.
                validators = (None, None)
            counts['fetched'] += 1
            h = utils.hash_text(text)
            images = utils.extract_image_urls(html, final_url, site_row['css_selector'])
            last_ver = db.latest_page_version(page_id)
            # Patterns only decide what counts as a change; the stored text stays
            # whole. Both sides are filtered, so editing the patterns is no change.
            old_seen = utils.drop_ignored(utils.without_invisible(last_ver['content_text']), ignore) if last_ver else None
            new_seen = utils.drop_ignored(text, ignore)
            # A page read in a new way is not a changed page: store it, report nothing.
            read_as = db.reading_settings(site_row)
            read_from = self._read_from(site_row, url, {FINAL_URL: final_url})
            reread = bool(last_ver and last_ver['read_as'] and last_ver['read_as'] != read_as)
            try:
                known = {utils.image_name(i) for i in json.loads(last_ver['image_urls'] or '[]')} if last_ver else set()
            except Exception:
                known = set()
            new_images = [i for i in images if utils.image_name(i) not in known]
            # Read in a new way, it is only the same when the whole text is: with the old
            # text kept, a later edit of the patterns showed what the new way leaves out.
            if last_ver and (last_ver['content_hash'] == h and not (reread and new_images) or old_seen == new_seen and not reread):
                if (last_ver['read_as'], last_ver['read_from']) != (read_as, read_from):
                    db.set_read(last_ver['id'], read_as, read_from)
                db.mark_page_archived(page_id, archived_at, validators)
                logger.info('No meaningful change for %s', url)
                continue
            # With the characters nobody sees: a misread í is an Ã and a soft hyphen.
            if last_ver and not last_ver['read_as'] and utils.was_misread(utils.drop_ignored(last_ver['content_text'], ignore), utils.drop_ignored(as_sent, ignore)):
                reread = True  # stored by an older version, which misread some letters
            # Sign the page, time and previous version together with the text's hash.
            record = envelope.build(url, archived_at, h, images, last_ver['content_hash_chain'] if last_ver else None)
            chain = utils.hash_text(record)
            try:
                signature = crypto_asym.sign_bytes(record.encode('utf-8'))
            except Exception:
                # Stored unsigned it would fail verify for good. The text is still there,
                # or has changed again, once the key can be read.
                logger.exception('Could not sign the new version of %s, not stored', url)
                counts['fetched'] -= 1
                counts['failed'] += 1
                db.set_page_status(page_id, 'failed (the signing key could not be used, see the log)')
                continue
            change = event = None
            if last_ver and not reread:
                added, removed = utils.compute_diff(old_seen, new_seen)
                change = (last_ver['id'], added, removed, new_images)
                event = {'event': 'changed', 'site_id': site_id, 'page_url': url, 'old_version_id': last_ver['id'],
                         'new_version_id': None, 'archived_at': archived_at,
                         'added': added, 'removed': removed, 'new_image_urls': new_images}
            new_vid = db.insert_version_with_change(site_id, page_id, archived_at, text, h, images,
                                                    signature=signature, content_hash_chain=chain, change=change,
                                                    envelope=record, prev_vid=last_ver['id'] if last_ver else None, read_as=read_as, read_from=read_from,
                                                    event=event if os.environ.get('WPS_WEBHOOK_URL') else None)
            if new_vid is None:
                logger.info('Another crawl stored a version of %s first, skipping', url)
                continue
            if change:
                self.changed.append(url)
            # anchor the signed record's hash, so the timestamp covers all of it, and store witness id (best-effort)
            try:
                from .anchor import anchor_hash
                witness, proof_path = anchor_hash(chain)
                with db.writing() as conn:
                    conn.execute('UPDATE PageVersions SET witness_tx_id=?, proof_path=?, proof_verified=? WHERE id=?', (witness, proof_path, 0, new_vid))
            except Exception as e:
                logger.warning('No proof of time for version %s of %s: %s', new_vid, url, e)
            logger.info('Stored new PageVersion id=%s for page=%s', new_vid, page_id)
            if event:
                event['new_version_id'] = new_vid
                notify_change(event)
            if self._settings_now(site_row, row) != self._settings(site_row):
                validators = (None, None)  # edited while the webhook was slow
            db.mark_page_archived(page_id, archived_at, validators)
        return counts

    def run_cycle(self):
        """Crawl every active site. Returns False, doing nothing, while another
        process is crawling into the same database: a cron run can start before the
        last one is done, and both would fetch every page."""
        with crawl_lock() as mine:
            if not mine:
                logger.warning('Another crawl is still running, skipping this one')
                return False
            db.check_writable()
            self.changed = []
            self.not_stored = None
            send_queued_webhooks()
            self._crawl_active_sites()
            send_queued_webhooks()

    def _crawl_active_sites(self):
        conn = db.get_conn()
        cur = conn.cursor()
        # The first site of every host, then the second ones: ten watches on one slow
        # host, each waiting for the one before, held up all others.
        ids, turns = [], Counter()
        for r in cur.execute("SELECT id, normalized_root FROM Sites WHERE active=1").fetchall():
            host = utils.site_host(urlparse(r['normalized_root'] or '').netloc)
            ids.append((turns[host], r['id']))
            turns[host] += 1
        ids = [site_id for _, site_id in sorted(ids)]
        for site_id in ids:
            # Read when its turn comes: it may have been edited or removed by then.
            s = cur.execute("SELECT * FROM Sites WHERE id=? AND active=1", (site_id,)).fetchone()
            if not s:
                continue
            self._current_page = None
            try:
                counts = self.crawl_site(s)
                status = crawl_status(counts)
                logger.info('Crawled site id=%s: %s pages read, %s failed, status=%s',
                            s['id'], counts['fetched'], counts['failed'], status)
                if status in ('error', 'blocked'):
                    # No page was read: keep last_crawled at the last crawl that read
                    # something, so it does not claim a check that never happened.
                    cur.execute("UPDATE Sites SET status=? WHERE id=? AND root_url=?", (status, s['id'], s['root_url']))
                else:
                    cur.execute("UPDATE Sites SET last_crawled=?, status=? WHERE id=? AND root_url=?",
                                (_now(), status, s['id'], s['root_url']))
                conn.commit()
            except Exception as e:
                if isinstance(e, sqlite3.OperationalError):
                    self.not_stored = e
                # Without this the only trace of a failed crawl is status='error'
                # in the Sites row, which is how a crash on the very first line of
                # crawl_site went unnoticed while the site sat at 303 discovered
                # pages and last_crawled=never.
                logger.exception('crawl_site failed for site id=%s root=%s',
                                 s['id'], s['root_url'])
                conn.rollback()  # or this connection's own lock blocks the next write
                self._note_failed_crawl(s)
        conn.close()

    def _note_failed_crawl(self, site_row):
        try:
            with db.writing() as conn:
                conn.execute("UPDATE Sites SET status='error' WHERE id=? AND root_url=?", (site_row['id'], site_row['root_url']))
            if self._current_page:
                # Counts as checked, or the page that broke the crawl comes first next time too.
                db.set_page_status(self._current_page, 'failed (error, see the log)')
        except Exception as e:
            # The database itself is locked or full. The other sites still get their turn.
            self.not_stored = e
            logger.exception('Could not store the failure of site id=%s', site_row['id'])

    @staticmethod
    def _is_gone(page_row):
        return (page_row['status'] or '').startswith(('gone', 'redirects to'))

    def _page_gone(self, page_row, last_ver, status, when):
        """Record that a page is no longer at its address; the webhook hears it once."""
        event = None
        if last_ver and not self._is_gone(page_row):
            event = {'event': 'gone', 'site_id': page_row['site_id'], 'page_url': page_row['url'],
                     'old_version_id': last_ver['id'], 'new_version_id': None, 'archived_at': when,
                     'added': '', 'removed': '', 'new_image_urls': []}
        db.set_page_status(page_row['id'], status, event if os.environ.get('WPS_WEBHOOK_URL') else None)
        if event:
            notify_change(event)

    @staticmethod
    def _is_elsewhere(site_row, page_row, last_ver, final_url):
        """True when a redirect led to a login form, or a page that used to answer by
        itself now redirects to another watched page. Its text was stored under the
        old address: a deleted post "changed" into the homepage, and every later edit
        there was reported twice. One that always redirected ("/latest", "/" to
        "/en/") is followed, as is one stored before this was written down."""
        url = page_row['url']
        if final_url == url:
            return False
        if LOGIN_PATH.search(urlparse(final_url).path) and not LOGIN_PATH.search(urlparse(url).path):
            return True
        if last_ver and not db.answered_itself(page_row['id']):
            return False
        netloc = urlparse(site_row['normalized_root']).netloc
        if utils.same_address(final_url, url, netloc):
            return False  # older databases can hold the http:// and https:// of a page as two
        other = db.find_page(site_row['id'], utils.normalize_url(final_url, netloc))
        # Whatever that page's status says, it answered just now. Only one that may not
        # be read is no use as the place to watch this text.
        return bool(other and other['id'] != page_row['id'] and other['status'] != 'blocked by robots.txt')

    @staticmethod
    def _without_twins(rows, root):
        """rows without the second of a page that an old database holds twice: as http://
        and https://, or, in a phpBB forum, once for every session id. All were read, and
        every change was reported as many times."""
        def rank(row):
            # The short address, without a session id: the site may refuse an old one.
            return bool(db.latest_page_version(row['id'])), row['url'].partition(':')[0] == urlparse(root).scheme, -len(row['url']), -row['id']
        best, twins = {}, set()
        for row in rows:
            try:
                key = utils.normalize_url(row['url'], urlparse(root).netloc)
            except ValueError:
                key = row['normalized_url']
            key = key.partition('://')[2]
            other = best.setdefault(key, row)
            if other is not row:
                best[key], worse = (row, other) if rank(row) > rank(other) else (other, row)
                twins.add(worse['id'])
                db.set_page_status(worse['id'], 'second address of a page')
        return [row for row in rows if row['id'] not in twins]

    @staticmethod
    def _read_from(site_row, url, resp_headers):
        """Where a redirect led, '' when the page answered at its own address."""
        final_url = resp_headers.get(FINAL_URL) or url
        return '' if utils.same_address(final_url, url, urlparse(site_row['normalized_root']).netloc) else final_url

    @staticmethod
    def _settings(row):
        """What decides how a site's pages are read and compared."""
        return tuple(row[k] for k in ('css_selector', 'whole_page', 'use_browser', 'ignore_patterns'))

    def _settings_now(self, site_row, page_row=None):
        """The settings as saved now, or None when the site, or page_row, is no longer
        there. Ids are used again, so others can have theirs."""
        conn = db.get_conn()
        row = conn.execute('SELECT * FROM Sites WHERE id=? AND root_url=?', (site_row['id'], site_row['root_url'])).fetchone()
        if row and page_row and not conn.execute('SELECT 1 FROM Pages WHERE id=? AND site_id=? AND url=?',
                                                 (page_row['id'], site_row['id'], page_row['url'])).fetchone():
            row = None
        conn.close()
        return self._settings(row) if row else None

    @staticmethod
    def _allowed(parser, user_agent, url):
        """robots.txt check; True when there are no rules or they cannot be checked."""
        if not parser:
            return True
        try:
            return parser.can_fetch(user_agent, url)
        except Exception:
            return True

    def _maybe_sleep(self, host, crawl_delay):
        """Ensure we respect crawl_delay by sleeping if needed. Per host: three pages of
        one shop, each watched on its own, were read at once."""
        last = self._last_request_time.get(host)
        if not last:
            return
        elapsed = time.time() - last
        # Never longer than the delay, also when the clock was set back.
        wait = min(crawl_delay - elapsed, crawl_delay)
        if wait and wait > 0:
            time.sleep(wait)
