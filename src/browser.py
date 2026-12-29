"""Load pages in a headless browser, for sites whose text is drawn by JavaScript.

Optional: needs the playwright package and a Chromium (`pip install playwright &&
playwright install chromium`), or an installed Google Chrome. Only sites with
"load pages in a browser" turned on use it.
"""
import logging
import os
import re
import signal
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup

from .http_client import FINAL_URL, MAX_BODY_BYTES, decode, is_private
from .utils import ascii_host

logger = logging.getLogger(__name__)

PAGE_TIMEOUT_MS = 30_000
# After that, how long its scripts may keep fetching. A slow answer cut off here
# leaves "Loading..." as the text of the page, which looks like a change.
SETTLE_TIMEOUT_MS = 15_000
# A page is done when it has asked for nothing this long. Timers get that long too.
QUIET_MS = 1_500
# Not worth waiting for: they bring no text, or never end.
NO_TEXT = ('image', 'media', 'font', 'eventsource', 'websocket', 'ping')
# How long handing over its html may take: a script stuck in a loop never does.
READ_TIMEOUT_MS = 10_000
# The longest get() may take in all. Some calls wait for ever when Chrome dies under them.
GET_SECONDS = 120


class BrowserMissing(Exception):
    """playwright or a browser for it is not installed."""


def _children():
    """Process ids of this thread's child processes; empty where there is no /proc."""
    try:
        return set(Path('/proc/thread-self/children').read_text().split())
    except OSError:
        return set()


class Browser:
    """Use as a context manager, from one thread. get() answers like http_client.get."""

    def __init__(self, user_agent):
        self.user_agent = user_agent
        self._private = {}  # host -> bool, looked up once per crawl
        self._public_page = True

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise BrowserMissing('playwright is not installed') from e
        before = _children()
        self._playwright = sync_playwright().start()
        self._helpers = _children() - before
        try:
            self._browser = self._launch()
        except Exception:
            self._playwright.stop()
            raise
        return self

    def _launch(self):
        from playwright.sync_api import Error
        chromium = self._playwright.chromium
        try:
            return chromium.launch(args=['--mute-audio'])
        except Error as own:
            try:
                return chromium.launch(channel='chrome', args=['--mute-audio'])
            except Error as chrome:
                if "Executable doesn't exist" not in str(own):
                    why = own  # it is there and does not start: a bare server lacks libraries
                elif 'is not found' not in str(chrome):
                    why = chrome
                else:
                    raise BrowserMissing('no browser found, run: playwright install chromium') from own
                logger.warning('The browser does not start: %s', why)
                raise BrowserMissing('the browser does not start, the log says why; often helps: sudo playwright install-deps chromium') from why

    def __exit__(self, *exc):
        try:
            self._browser.close()
        finally:
            self._playwright.stop()

    def _kill(self):
        """End playwright's helper process, and Chrome with it, from another thread:
        the call that hangs then raises."""
        logger.warning('The browser hangs, ending it')
        for pid in self._helpers:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass  # gone already

    def _restart(self):
        try:
            self.__exit__()
        except Exception:
            pass  # it is dead already
        self.__enter__()

    def _is_private(self, url):
        host = urlparse(url).hostname
        if host not in self._private:
            self._private[host] = is_private(url)
        return self._private[host]

    def _off_limits(self, url):
        """As in http_client: a public site must not read our own network."""
        return bool(self._public_page and urlparse(url).hostname and self._is_private(url))

    def _strayed(self, url, page):
        """True when a public page led into this network. The route in get() does not
        see the later hops of a redirect."""
        if self._is_private(url) or not self._is_private(page.url):
            return False
        logger.warning('%s redirected to the private address %s, not read', url, page.url)
        return True

    def get(self, url):
        """(status, response headers, html once its scripts have run). Status 0
        when the page did not load; the html is empty when it is not a web page."""
        watchdog = threading.Timer(GET_SECONDS, self._kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            return self._get(url)
        except Exception as e:
            logger.warning('Browser failed on %s, starting a new one: %s', url, str(e).partition('\n')[0])
        finally:
            watchdog.cancel()
        self._restart()
        return 0, {}, ''

    def _get(self, url):
        from playwright.sync_api import Error
        self._public_page = not self._is_private(url)
        # With the login in the page's address, Chrome refuses the page's own fetch('/api').
        typed, parts = url, urlparse(url)
        login, _, host = parts.netloc.rpartition('@')
        user, _, password = login.partition(':')
        url = parts._replace(netloc=host).geturl()
        # Spelled as Chrome does, or it does not get the login.
        origin = '%s://%s' % (parts.scheme, ascii_host(host).removesuffix({'http': ':80', 'https': ':443'}[parts.scheme]))
        # A new one for every page: what one page's scripts keep ("3 free articles read",
        # "recently viewed") changed the text of the next.
        self._context = self._browser.new_context(user_agent=self.user_agent, accept_downloads=False,
                                                  service_workers='block', http_credentials={
                                                      'username': unquote(user), 'password': unquote(password),
                                                      'origin': origin} if login else None)
        # On the context, not the page: a script could open a window or a socket,
        # read something in this network with it and send it out.
        self._context.route('**/*', lambda route: route.abort() if self._off_limits(route.request.url) else route.continue_())
        self._context.route_web_socket(re.compile(''), lambda ws: ws.close() if self._off_limits(ws.url) else ws.connect_to_server())
        page = self._context.new_page()
        waiting = set()  # requests without an answer yet
        page.on('request', lambda r: r.resource_type in NO_TEXT or waiting.add(r))
        page.on('requestfinished', waiting.discard)
        page.on('requestfailed', waiting.discard)
        downloads = set()
        page.on('download', lambda d: downloads.add(d.url))
        answers = []  # to the page itself: redirects, and where its scripts went
        page.on('response', lambda r: answers.append(r)
                if r.request.is_navigation_request() and r.frame == page.main_frame else None)
        try:
            r = page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT_MS)
            if r is None:
                return 0, {}, ''
            if self._strayed(url, page):
                return 0, {}, ''
            self._settle(page, waiting)
            r = self._shown(answers, downloads, r)
            if r.status in (403, 429, 503):
                # Often a "checking your browser" page that loads the real one next.
                page.wait_for_timeout(2 * QUIET_MS)
                self._settle(page, waiting)
                r = self._shown(answers, downloads, r)
            if page.url.startswith('chrome-error:') and answers and answers[-1].status >= 400:
                return answers[-1].status, {}, ''  # an error answer without a body
            if page.url.startswith('chrome-error:'):
                logger.warning('%s went on to an address that does not answer', url)
                return 0, {}, ''
            headers = r.headers
            if 'html' not in headers.get('content-type', 'text/html').lower():
                # Chromium wraps text and images in a page of its own.
                if not headers['content-type'].lower().startswith('text/plain'):
                    return r.status, headers, ''
                if page.evaluate('document.documentElement.textContent.length') > MAX_BODY_BYTES:
                    logger.warning('%s: text over %s bytes, not read', url, MAX_BODY_BYTES)
                    return r.status, headers, ''
                if 'charset' in headers['content-type'].lower():
                    html = r.text()
                else:
                    # Chrome takes UTF-8 without a charset for Latin-1, in r.body() too.
                    raw = self._context.request.get(r.url, max_redirects=0, timeout=PAGE_TIMEOUT_MS)
                    if raw.status != r.status:
                        return raw.status, raw.headers, ''
                    html = decode(raw.body(), 'text/plain', None, lambda: None)
            else:
                html = self._html(page)
            if self._strayed(url, page):  # again: a script can move a page once it has loaded
                return 0, {}, ''
            if len(html) > MAX_BODY_BYTES:
                logger.warning('%s: page over %s bytes, not read', url, MAX_BODY_BYTES)
                return r.status, headers, ''
            # Back at the address asked for, whatever route its scripts took?
            final = typed if page.url.partition('#')[0] == url.partition('#')[0] else r.url
            return r.status, {**headers, FINAL_URL: final}, html
        except Error as e:
            if not self._browser.is_connected():
                raise
            if 'Download is starting' in str(e):
                return 200, {'content-type': 'application/octet-stream'}, ''
            if answers and answers[-1].status >= 400:
                # An error answer with an empty body makes goto fail.
                return answers[-1].status, {}, ''
            logger.warning('Browser could not load %s: %s', url, str(e).splitlines()[0])
            return 0, {}, ''
        finally:
            self._context.close()  # and the windows it opened

    @staticmethod
    def _settle(page, waiting):
        """Wait until the page has asked for nothing for a while, within a limit:
        some pages poll for ever."""
        end = time.monotonic() + SETTLE_TIMEOUT_MS / 1000
        asked = []
        note = asked.append
        page.on('request', note)
        quiet_since = time.monotonic()
        while time.monotonic() < end and time.monotonic() - quiet_since < QUIET_MS / 1000:
            page.wait_for_timeout(100)
            if waiting or any(r.resource_type not in NO_TEXT for r in asked):
                asked.clear()
                quiet_since = time.monotonic()
        page.remove_listener('request', note)

    @staticmethod
    def _shown(answers, downloads, first):
        """The answer that the page on screen came from: the last one. The address is
        no help, as scripts rewrite it."""
        return next((r for r in reversed(answers) if not 300 <= r.status < 400 and r.status not in (204, 205)
                     and r.url not in downloads), first)

    @staticmethod
    def _html(page):
        # The size is checked in the page: 240 MB handed over took over 1 GB here.
        html = page.wait_for_function('''max => {
            const roots = [];
            const collect = node => node.querySelectorAll('*').forEach(e => { if (e.shadowRoot) { roots.push(e.shadowRoot); collect(e.shadowRoot); } });
            collect(document);
            const top = document.documentElement;
            // '' +: a script can put anything in place of outerHTML; text has an honest length.
            const html = '' + (roots.length && top.getHTML ? '<html>' + top.getHTML({shadowRoots: roots}) + '</html>' : top.outerHTML);
            return html.length > max || html || ' ';
        }''', arg=MAX_BODY_BYTES, timeout=READ_TIMEOUT_MS).json_value()
        if html is True:
            return 'x' * (MAX_BODY_BYTES + 1)
        # Half an emoji, cut by a script, cannot be stored as UTF-8.
        html = html.encode('utf-8', 'replace').decode('utf-8')
        if 'shadowrootmode' in html:
            # Text inside a web component comes in a <template>, which is not shown as a rule.
            soup = BeautifulSoup(html, 'lxml')
            for root in soup.find_all('template', shadowrootmode=True):
                root.name = 'div'
            html = str(soup)
        return html
