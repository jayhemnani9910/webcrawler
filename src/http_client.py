import codecs
import ipaddress
import math
import requests
import socket
import time
import logging
from typing import Optional, Tuple
from urllib.parse import urlparse

from bs4.dammit import EncodingDetector

logger = logging.getLogger(__name__)

# Bodies larger than this are not read. A page that size is almost always a
# misdetected download, and the whole body used to be held in memory.
MAX_BODY_BYTES = 5_000_000
# Statuses worth another try: rate limited, or a gateway that may recover.
RETRY_STATUSES = (429, 502, 503, 504)
# Added to the response headers: the address that answered, after redirects.
FINAL_URL = 'x-final-url'


def _is_text_type(content_type: str) -> bool:
    return not content_type or 'html' in content_type or 'xml' in content_type or content_type.startswith('text/')


def _sniff_encoding(body: bytes, is_html: bool) -> Optional[str]:
    """The encoding of a body whose Content-Type names none; None when unclear.

    Guessing from the letters alone stored "Café" as "CafÃ©", and one more line on
    the page could flip the guess and show up as a change."""
    declared = EncodingDetector.find_declared_encoding(body, is_html=is_html)
    if declared:
        # As browsers do: Latin-1 means windows-1252, and a page whose <meta> can
        # be read byte by byte is not UTF-16.
        declared = {'iso-8859-1': 'cp1252', 'latin-1': 'cp1252', 'utf-16': 'utf-8', 'utf-16le': 'utf-8'}.get(declared, declared)
        try:
            return codecs.lookup(declared).name
        except LookupError:
            pass
    try:
        body.decode('utf-8')
        return 'utf-8'
    except UnicodeDecodeError:
        return None


def is_private(url: str) -> bool:
    """True when url's host is, or resolves to, an address off the public internet."""
    try:
        infos = socket.getaddrinfo(urlparse(url).hostname, None)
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
            r = requests.get(url, headers=hdrs, timeout=timeout, stream=True)
            if r.status_code in RETRY_STATUSES and attempt < retries - 1:
                wait = _retry_wait(r, attempt)
                # Give the connection back before waiting.
                r.close()
                logger.warning('GET %s answered %s (attempt %s), retrying in %ss', url, r.status_code, attempt+1, wait)
                time.sleep(wait)
                continue
            with r:
                if _leads_inside(r):
                    logger.warning('GET %s redirected to the private address %s, not read', url, r.url)
                    return 0, {}, ''
                content_type = r.headers.get('content-type', '').lower()
                if r.status_code == 304 or not _is_text_type(content_type):
                    return r.status_code, r.headers, ''
                body = bytearray()
                for chunk in r.iter_content(64 * 1024):
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        logger.warning('GET %s: body over %s bytes, not read', url, MAX_BODY_BYTES)
                        return r.status_code, r.headers, ''
                # Hand the bytes back to requests so .text keeps its decoding rules.
                r._content = bytes(body)
                if 'charset' not in content_type:
                    # requests falls back to ISO-8859-1 for any text/* response whose
                    # Content-Type declares no charset, so a UTF-8 page comes back as
                    # mojibake. Sniff the body instead when the server did not say.
                    r.encoding = _sniff_encoding(r._content, 'html' in content_type) or r.apparent_encoding or r.encoding
                r.headers[FINAL_URL] = r.url
                return r.status_code, r.headers, r.text
        except Exception as e:
            last_exc = e
            logger.warning('GET %s failed (attempt %s): %s', url, attempt+1, e)
            time.sleep(1 + attempt)
    logger.error('GET %s failed after %s attempts: %s', url, retries, last_exc)
    return 0, {}, ''
