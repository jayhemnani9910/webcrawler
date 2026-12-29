import codecs
import ctypes
import ipaddress
import math
import re
import requests
from requests.utils import get_auth_from_url
import socket
import threading
import time
import logging
from typing import Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse

from bs4.dammit import EncodingDetector

logger = logging.getLogger(__name__)

# Bodies larger than this are not read. A page that size is almost always a
# misdetected download, and the whole body used to be held in memory.
MAX_BODY_BYTES = 5_000_000
# Statuses worth another try: rate limited, or a gateway that may recover.
RETRY_STATUSES = (429, 502, 503, 504)
# The longest a body may take. A page that never ends held up every other site.
MAX_BODY_SECONDS = 60
# What browsers read these charsets as: larger sets, with letters such as "€" and
# "①" that the strict ones turn into "\ufffd".
BROWSER_CODECS = {'iso8859-1': 'cp1252', 'ascii': 'cp1252', 'shift_jis': 'cp932',
                  'gb2312': 'gb18030', 'gbk': 'gb18030', 'euc_kr': 'cp949', 'iso8859-9': 'cp1254', 'tis-620': 'cp874'}
# Python codecs that are no page's charset. Reading 400 KB as punycode took 6 seconds.
NOT_CHARSETS = ('punycode', 'idna', 'utf-7', 'unicode-escape', 'raw-unicode-escape')
# Added to the response headers: the address that answered, after redirects.
FINAL_URL = 'x-final-url'
# In the headers of an answer with status 0: why, where the owner can use it.
FAILURE = 'x-failure'


def _is_text_type(content_type: str) -> bool:
    if content_type.startswith('text/event-stream'):
        return False  # never ends
    return not content_type or 'html' in content_type or 'xml' in content_type or content_type.startswith('text/')


def decode(body: bytes, content_type: str, charset: Optional[str], guess) -> str:
    """The text of a body: by the charset the server sent, else the one in the page's
    <meta>, else UTF-8 if it fits, else guess().

    Without a charset the letters alone used to decide: "Café" was stored as "CafÃ©",
    and one more line on the page could flip the guess and show up as a change."""
    if body.startswith(codecs.BOM_UTF8):
        return body[3:].decode('utf-8', 'replace')
    names = [charset]
    if not charset:
        head = re.sub(rb'<!--.*?-->', b'', body[:8192], flags=re.S)  # a <meta> in a comment does not count
        names = [EncodingDetector.find_declared_encoding(head, is_html='html' in content_type)]
        if (names[0] or '').startswith('utf-16'):
            names = ['utf-8']  # its <meta> could be read byte by byte, so it is not
    for name in names:
        try:
            name = codecs.lookup(name or '').name
            if name.replace('_', '-') in NOT_CHARSETS:
                continue
            return body.decode(BROWSER_CODECS.get(name, name), 'replace')
        except (LookupError, UnicodeError):
            pass  # not a real charset, such as "undefined"
    try:
        return body.decode('utf-8')
    except UnicodeDecodeError:
        return body.decode(guess() or 'cp1252', 'replace')


def is_private(url: str) -> bool:
    """True when url's host is, or resolves to, an address off the public internet."""
    try:
        # %31%32%37.0.0.1 is decoded on the way out too.
        infos = socket.getaddrinfo(unquote(urlparse(url).hostname or ''), None)
    except (OSError, UnicodeError):
        return False
    return any(not ipaddress.ip_address(i[4][0].split('%')[0]).is_global for i in infos)


def _leads_inside(r) -> bool:
    """True when a public site redirected into this machine or its network, where
    the answer (a router page, cloud credentials) must not end up in the search
    index. A private site you chose to watch may redirect as it likes."""
    hops = [h.url for h in r.history] + [r.url]
    return len(hops) > 1 and not is_private(hops[0]) and any(is_private(u) for u in hops[1:])


def _retry_wait(r, attempt: int) -> float:
    try:
        wait = float(r.headers.get('Retry-After', ''))
    except ValueError:
        return 1 + attempt
    # A negative or nan value made time.sleep raise.
    if not math.isfinite(wait) or wait < 0:
        return 1 + attempt
    return min(wait, 60.0)


class TooSlow(Exception):
    """A whole request took longer than it may."""


def within(seconds, work):
    """work()'s result; raises TooSlow when it takes longer than seconds. The timeout
    of requests starts again with every byte, so a server that drips its headers, or
    sends packed data that unpacks to nothing, held up every other site for good."""
    result = {}

    def run():
        try:
            result['value'] = work()
        except BaseException as e:
            result['error'] = e
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        # Raised inside the thread at its next step, which closes the connection.
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), ctypes.py_object(TooSlow))
        raise TooSlow('no full answer within %s seconds' % seconds)
    if 'error' in result:
        raise result['error']
    return result['value']


def _drop_redirect_body(r, *args, **kwargs):
    """requests reads the body of every redirect whole: 600 KB unpacked to over 1 GB."""
    if r.is_redirect:
        r.close()
        r._content, r._content_consumed = b'', True


class LeadsInside(Exception):
    """A public site redirects into this machine or its network."""


class _Session(requests.Session):
    def should_strip_auth(self, old_url, new_url):
        """requests drops the login when a redirect leads to another host. host and
        www.host are one site, which a link between them does not leave either."""
        return super().should_strip_auth(*(re.sub(r'^(https?://([^/?#@]*@)?)www\.', r'\1', url, flags=re.I) for url in (old_url, new_url)))


def _get(url, **kwargs):
    def stop_at_the_door(r, *args, **kwargs):
        # Before the request goes there: a look at a router page can already do something.
        if r.is_redirect:
            target = urljoin(r.url, r.headers['location'])
            if is_private(target) and not is_private(url):
                raise LeadsInside('redirects to the private address %s, not read' % target)
    kwargs.update(stream=True, hooks={'response': [_drop_redirect_body, stop_at_the_door]})
    user, password = get_auth_from_url(url)
    if not user and not password:
        return requests.get(url, **kwargs)
    with _Session() as session:
        # As browsers send it. requests takes Latin-1, and fails on a Polish password.
        return session.get(url, auth=(user.encode(), password.encode()), **kwargs)


def get_file(url: str, user_agent: str, limit: int) -> Tuple[int, bytes]:
    """(status, body) of a robots.txt or sitemap, the body cut off at limit bytes
    unpacked: a small gzipped answer can unpack to gigabytes. Raises on no answer;
    status 0 when a public site redirected into this network."""
    def read():
        with _get(url, headers={'User-Agent': user_agent}, timeout=10) as r:
            if _leads_inside(r):
                logger.warning('GET %s redirected to the private address %s, not read', url, r.url)
                return 0, b''
            body = bytearray()
            started = time.monotonic()
            for chunk in r.iter_content(1024):
                body += chunk
                if len(body) > limit or time.monotonic() - started > MAX_BODY_SECONDS:
                    break
            return r.status_code, bytes(body[:limit])
    try:
        return within(MAX_BODY_SECONDS + 10, read)
    except LeadsInside as e:
        logger.warning('GET %s %s', url, e)
        return 0, b''


def _read_page(url, hdrs, timeout, retry_wait):
    """One GET as (status, headers, text), or the seconds to wait before the next try."""
    r = _get(url, headers=hdrs, timeout=timeout)
    with r:
        if r.status_code in RETRY_STATUSES and retry_wait is not None:
            wait = _retry_wait(r, retry_wait)
            logger.warning('GET %s answered %s, retrying in %ss', url, r.status_code, wait)
            return wait
        if _leads_inside(r):
            logger.warning('GET %s redirected to the private address %s, not read', url, r.url)
            return 0, {}, ''
        content_type = r.headers.get('content-type', '').lower()
        r.headers[FINAL_URL] = r.url
        if r.status_code == 304 or not _is_text_type(content_type):
            return r.status_code, r.headers, ''
        body = bytearray()
        started = time.monotonic()
        # Small pieces, so that a slow body is noticed between two of them.
        for chunk in r.iter_content(1024):
            body += chunk
            if len(body) > MAX_BODY_BYTES or time.monotonic() - started > MAX_BODY_SECONDS:
                logger.warning('GET %s: body over %s bytes or %s seconds, not read', url, MAX_BODY_BYTES, MAX_BODY_SECONDS)
                return r.status_code, r.headers, ''
        r._content = bytes(body)  # for apparent_encoding
        charset = r.encoding if 'charset' in content_type else None
        return r.status_code, r.headers, decode(r._content, content_type, charset, lambda: r.apparent_encoding)


def get(url: str, headers: Optional[dict]=None, etag: Optional[str]=None, last_modified: Optional[str]=None, retries: int=3, timeout: int=15) -> Tuple[int, dict, str]:
    """Perform GET with optional conditional headers and retries. Returns (status_code, resp_headers, text_or_empty).

    If 304 Not Modified returned, text will be empty. The body is streamed: it is
    not read at all for non-text content types, and not past MAX_BODY_BYTES (the
    text is then empty). 429 and 502-504 are retried like connection errors.
    """
    hdrs = headers.copy() if headers else {}
    if etag:
        hdrs['If-None-Match'] = etag
    if last_modified:
        hdrs['If-Modified-Since'] = last_modified
    last_exc = None
    for attempt in range(retries):
        try:
            answer = within(MAX_BODY_SECONDS + timeout, lambda: _read_page(
                url, hdrs, timeout, attempt if attempt < retries - 1 else None))
            if isinstance(answer, tuple):
                return answer
            time.sleep(answer)
        except (TooSlow, LeadsInside) as e:
            logger.warning('GET %s given up: %s', url, e)
            return 0, {}, ''
        except Exception as e:
            last_exc = e
            logger.warning('GET %s failed (attempt %s): %s', url, attempt+1, e)
            time.sleep(1 + attempt)
    logger.error('GET %s failed after %s attempts: %s', url, retries, last_exc)
    if 'CERTIFICATE_VERIFY_FAILED' in str(last_exc):
        return 0, {FAILURE: 'bad certificate'}, ''
    if isinstance(last_exc, requests.exceptions.TooManyRedirects):
        return 0, {FAILURE: 'redirects in circles'}, ''
    return 0, {}, ''
