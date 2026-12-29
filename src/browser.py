"""Load pages in a headless browser, for sites whose text is drawn by JavaScript.

Optional: needs the playwright package and a Chromium (`pip install playwright &&
playwright install chromium`), or an installed Google Chrome. Only sites with
"load pages in a browser" turned on use it.
"""
import logging
import re
from urllib.parse import urlparse

from .http_client import FINAL_URL, MAX_BODY_BYTES, is_private

logger = logging.getLogger(__name__)

PAGE_TIMEOUT_MS = 30_000
# After the page has loaded, how long its scripts may keep fetching.
SETTLE_TIMEOUT_MS = 5_000
# How long handing over its html may take: a script stuck in a loop never does.
READ_TIMEOUT_MS = 10_000


class BrowserMissing(Exception):
    """playwright or a browser for it is not installed."""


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
        self._playwright = sync_playwright().start()
        try:
            self._browser = self._launch()
            self._context = self._browser.new_context(user_agent=self.user_agent, accept_downloads=False,
                                                      service_workers='block')
            # On the context, not the page: a script could open a window or a socket,
            # read something in this network with it and send it out.
            self._context.route('**/*', lambda route: route.abort() if self._off_limits(route.request.url) else route.continue_())
            self._context.route_web_socket(re.compile(''), lambda ws: ws.close() if self._off_limits(ws.url) else ws.connect_to_server())
        except Exception:
            self._playwright.stop()
            raise
        return self

    def _launch(self):
        from playwright.sync_api import Error
        chromium = self._playwright.chromium
        try:
            return chromium.launch(args=['--mute-audio'])
        except Error:
            try:
                return chromium.launch(channel='chrome', args=['--mute-audio'])
            except Error as e:
                raise BrowserMissing('no browser found, run: playwright install chromium') from e

    def __exit__(self, *exc):
        try:
            self._browser.close()
        finally:
            self._playwright.stop()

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
        from playwright.sync_api import Error, TimeoutError
        self._public_page = not self._is_private(url)
        page = self._context.new_page()
        answers = []  # (status, url) of the page itself, redirects included
        page.on('response', lambda r: answers.append((r.status, r.url))
                if r.request.is_navigation_request() and r.frame == page.main_frame else None)
        try:
            r = page.goto(url, wait_until='load', timeout=PAGE_TIMEOUT_MS)
            if r is None:
                return 0, {}, ''
            if self._strayed(url, page):
                return 0, {}, ''
            try:
                page.wait_for_load_state('networkidle', timeout=SETTLE_TIMEOUT_MS)
            except TimeoutError:
                pass  # a page that polls forever; take what is there
            headers = r.headers
            if 'html' not in headers.get('content-type', 'text/html').lower():
                # Chromium wraps text and images in a page of its own.
                if not headers['content-type'].lower().startswith('text/plain'):
                    return r.status, headers, ''
                html = r.text()
            else:
                # The size is checked in the page: 240 MB handed over took over 1 GB here.
                html = page.wait_for_function('max => { const h = document.documentElement.outerHTML; return h.length > max ? "x".repeat(max + 1) : h }',
                                              arg=MAX_BODY_BYTES, timeout=READ_TIMEOUT_MS).json_value()
                # Half an emoji, cut by a script, cannot be stored as UTF-8.
                html = html.encode('utf-8', 'replace').decode('utf-8')
            if self._strayed(url, page):  # again: a script can move a page once it has loaded
                return 0, {}, ''
            if len(html) > MAX_BODY_BYTES:
                logger.warning('%s: page over %s bytes, not read', url, MAX_BODY_BYTES)
                return r.status, headers, ''
            # Not page.url: scripts rewrite the address bar without going anywhere.
            return r.status, {**headers, FINAL_URL: answers[-1][1] if answers else r.url}, html
        except Error as e:
            if 'Download is starting' in str(e):
                return 200, {'content-type': 'application/octet-stream'}, ''
            if answers and answers[-1][0] >= 400:
                # An error answer with an empty body makes goto fail.
                return answers[-1][0], {}, ''
            logger.warning('Browser could not load %s: %s', url, str(e).splitlines()[0])
            return 0, {}, ''
        finally:
            for opened in self._context.pages:  # and the windows it opened
                opened.close()
