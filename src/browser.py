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
from pathlib import Path
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .http_client import FINAL_URL, MAX_BODY_BYTES, is_private

logger = logging.getLogger(__name__)

PAGE_TIMEOUT_MS = 30_000
# How long pictures and the like may take once the text is there.
LOAD_TIMEOUT_MS = 10_000
# After that, how long its scripts may keep fetching. A slow answer cut off here
# leaves "Loading..." as the text of the page, which looks like a change.
SETTLE_TIMEOUT_MS = 15_000
# And how long they get for text that comes from a timer.
PAUSE_MS = 1_500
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
        page = self._context.new_page()
        answers = []  # to the page itself: redirects, and where its scripts went
        page.on('response', lambda r: answers.append(r)
                if r.request.is_navigation_request() and r.frame == page.main_frame else None)
        try:
            r = page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT_MS)
            if r is None:
                return 0, {}, ''
            if self._strayed(url, page):
                return 0, {}, ''
            self._settle(page)
            r = self._shown(page, answers, r)
            if r.status in (403, 429, 503):
                # Often a "checking your browser" page that loads the real one next.
                page.wait_for_timeout(SETTLE_TIMEOUT_MS / 3)
                self._settle(page)
                r = self._shown(page, answers, r)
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
                html = r.text()
            else:
                html = self._html(page)
            if self._strayed(url, page):  # again: a script can move a page once it has loaded
                return 0, {}, ''
            if len(html) > MAX_BODY_BYTES:
                logger.warning('%s: page over %s bytes, not read', url, MAX_BODY_BYTES)
                return r.status, headers, ''
            return r.status, {**headers, FINAL_URL: r.url}, html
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
            for opened in self._context.pages:  # and the windows it opened
                opened.close()

    @staticmethod
    def _settle(page):
        """Wait until the page has what it is going to show, within limits: a picture
        may never come, and some pages poll for ever."""
        from playwright.sync_api import TimeoutError
        for state, limit in (('load', LOAD_TIMEOUT_MS), ('networkidle', SETTLE_TIMEOUT_MS)):
            try:
                page.wait_for_load_state(state, timeout=limit)
            except TimeoutError:
                pass
        page.wait_for_timeout(PAUSE_MS)
        try:
            page.wait_for_load_state('networkidle', timeout=PAUSE_MS)
        except TimeoutError:
            pass

    @staticmethod
    def _shown(page, answers, first):
        """The answer that the page on screen came from. A script may have gone on to
        another page, or only have rewritten the address, or started a download."""
        now = page.url.partition('#')[0]
        return next((r for r in reversed(answers) if r.url.partition('#')[0] == now), first)

    @staticmethod
    def _html(page):
        # The size is checked in the page: 240 MB handed over took over 1 GB here.
        html = page.wait_for_function('''max => {
            const roots = [];
            const collect = node => node.querySelectorAll('*').forEach(e => { if (e.shadowRoot) { roots.push(e.shadowRoot); collect(e.shadowRoot); } });
            collect(document);
            const top = document.documentElement;
            const html = roots.length && top.getHTML ? '<html>' + top.getHTML({shadowRoots: roots}) + '</html>' : top.outerHTML;
            return html.length > max ? 'x'.repeat(max + 1) : html;
        }''', arg=MAX_BODY_BYTES, timeout=READ_TIMEOUT_MS).json_value()
        # Half an emoji, cut by a script, cannot be stored as UTF-8.
        html = html.encode('utf-8', 'replace').decode('utf-8')
        if 'shadowrootmode' in html:
            # Text inside a web component comes in a <template>, which is not shown as a rule.
            soup = BeautifulSoup(html, 'lxml')
            for root in soup.find_all('template', shadowrootmode=True):
                root.name = 'div'
            html = str(soup)
        return html
