import difflib
import re
from collections import Counter
from urllib.parse import urldefrag, urlparse, urljoin, urlunparse, parse_qsl, urlencode
import hashlib
import soupsieve
from bs4 import BeautifulSoup, NavigableString, Tag
from readability import Document

TRACKING_PARAMS = re.compile(r'^(utm_|fbclid$|gclid$|phpsessid$|jsessionid$|session_?id$)', re.I)

def clean_site_url(url: str) -> str:
    """A typed address as a full http(s) URL without its #part. "example.com"
    means https. Raises ValueError when it cannot be a web address."""
    url = url.strip()
    if '://' not in url:
        url = 'https://' + url
    url = urldefrag(url).url
    p = urlparse(url)
    if p.scheme.lower() not in ('http', 'https') or not p.hostname or ' ' in url:
        raise ValueError('not a web address: %s' % url)
    p.port  # raises ValueError when it is not a number
    return url


def normalize_root(url: str) -> str:
    # Keeps "www.": the crawler fetches this address, and some sites answer only there.
    p = urlparse(url)
    return f"{p.scheme.lower() or 'https'}://{p.netloc.lower()}"

def normalize_url(url: str, root_netloc: str) -> str:
    p = urlparse(url)
    scheme = p.scheme or 'https'
    netloc = p.netloc.lower()
    path = p.path or '/'
    # drop tracking params
    qs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k)]
    query = urlencode(qs)
    # enforce same domain, treating the scheme's default port as equivalent to no port
    default_port = {'http': ':80', 'https': ':443'}.get(scheme)
    netloc_cmp = netloc[:-len(default_port)] if default_port and netloc.endswith(default_port) else netloc
    root_cmp = root_netloc[:-len(default_port)] if default_port and root_netloc.endswith(default_port) else root_netloc
    # Fold only "www." into the root host. Folding every subdomain gave
    # blog.example.com/about and example.com/about one normalized_url, and the
    # unique key on it dropped the second page.
    if netloc_cmp.removeprefix('www.') == root_cmp.removeprefix('www.'):
        netloc = root_netloc
    return urlunparse((scheme, netloc, path.rstrip('/') or '/', '', query, ''))

def extract_readable_text(html: str) -> str:
    try:
        doc = Document(html)
        content = doc.summary()
        soup = BeautifulSoup(content, 'lxml')
        text = soup.get_text('\n')
        # collapse whitespace
        text = '\n'.join([line.strip() for line in text.splitlines() if line.strip()])
        return text
    except Exception:
        # Plain get_text() here also returned the page's scripts and styles.
        return extract_page_text(html)


# Tags that start a new line on screen. Everything else, table cells included,
# stays on the line it is in, so a change reads "Bread $6" and not just "$6".
BLOCK_TAGS = {'address', 'article', 'aside', 'blockquote', 'br', 'caption', 'dd', 'details', 'dialog', 'div', 'dl', 'dt',
              'fieldset', 'figcaption', 'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'legend',
              'li', 'main', 'ol', 'option', 'p', 'pre', 'section', 'summary', 'table', 'tr', 'ul'}
# On the same line, but not glued to what follows.
SPACED_TAGS = {'td', 'th', 'button', 'label', 'select', 'textarea'}
UNSEEN_TAGS = {'head', 'script', 'style', 'noscript', 'template', 'svg', 'nav'}


def check_user_agent(user_agent: str):
    """A user agent trimmed, None when blank. Raises ValueError when it cannot go
    out as an HTTP header: requests then raised on every fetch for the site."""
    user_agent = (user_agent or '').strip() or None
    if user_agent and not all(32 <= ord(c) < 256 and c != '\x7f' for c in user_agent):
        raise ValueError('User agent must be one line of plain characters')
    return user_agent


def check_selector(selector: str):
    """A CSS selector trimmed, None when blank. Raises ValueError when it is not one."""
    selector = (selector or '').strip()
    if not selector:
        return None
    try:
        soupsieve.compile(selector)
    except (soupsieve.SelectorSyntaxError, NotImplementedError) as e:  # the second: p::text
        raise ValueError('%s: %s' % (selector, str(e).splitlines()[0])) from e
    return selector


def extract_page_text(html: str, selector: str = None) -> str:
    """All the text a visitor sees, menus aside, one line per block or table row.
    With a CSS selector, only the text inside the elements it matches.

    extract_readable_text keeps only the main article and can drop a price table
    or an opening-hours box whole, so a change there was never noticed."""
    out = []
    # A stack, not recursion: broken pages nest deeper than Python allows. Strings
    # on it are separators to write once the tag before them is done.
    soup = BeautifulSoup(html, 'lxml')
    stack = [(soup, False)]
    if selector:
        matches = soup.select(selector)
        ids = {id(m) for m in matches}
        stack = []
        for m in reversed(matches):
            # A match inside another match is already part of its text.
            if not any(id(parent) in ids for parent in m.parents):
                stack.append(('\n', False))
                in_pre = m.name == 'pre' or m.find_parent('pre') is not None
                stack.extend((child, in_pre) for child in reversed(m.contents))
    while stack:
        node, in_pre = stack.pop()
        if type(node) is NavigableString:
            # Line breaks in the source are only spaces on screen, except in <pre>.
            out.append(node if in_pre else re.sub(r'\s+', ' ', node))
        elif type(node) is str:
            out.append(node)
        elif isinstance(node, Tag) and node.name not in UNSEEN_TAGS:
            if node.name in BLOCK_TAGS:
                out.append('\n')
                stack.append(('\n', False))
            elif node.name in SPACED_TAGS:
                stack.append((' ', False))
            inside = in_pre or node.name == 'pre'
            stack.extend((child, inside) for child in reversed(node.contents))
    lines = (' '.join(line.split()) for line in ''.join(out).splitlines())
    return '\n'.join(line for line in lines if line)


def compile_ignore_patterns(patterns: str) -> list:
    """One regular expression per line; blank lines are skipped. Raises
    ValueError naming the first line that is not a valid expression."""
    compiled = []
    for line in (patterns or '').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rx = re.compile(line, re.MULTILINE)
        except (re.error, OverflowError, RecursionError) as e:
            raise ValueError('%s: %s' % (line[:200], e)) from e
        compiled.append(rx)
    return compiled


def drop_ignored(text: str, compiled: list) -> str:
    """text without what the patterns match, for comparing two versions. Lines
    left blank go too, so an ignored line that comes and goes is no change."""
    if not compiled:
        return text
    for rx in compiled:
        text = rx.sub('', text)
    return '\n'.join(line.strip() for line in text.splitlines() if line.strip())


def hash_text(text: str) -> str:
    h = hashlib.sha256()
    if isinstance(text, str):
        text = text.encode('utf-8')
    h.update(text)
    return h.hexdigest()

def link_base(soup, url: str) -> str:
    """The address relative links on a page start from: its <base href>, or url."""
    tag = soup.find('base', href=True)
    try:
        # A very long one, repeated in front of every image, filled the memory.
        return urljoin(url, tag['href']) if tag and len(tag['href']) <= 2000 else url
    except ValueError:
        return url


def image_name(url: str) -> str:
    """An image's address without the ?v=123 of a file, which only defeats caches."""
    path = url.partition('?')[0]
    return path if re.search(r'\.(jpe?g|png|gif|webp|avif|svg|ico)$', path, re.I) else url


# Images kept per page.
MAX_IMAGES = 2000


def extract_image_urls(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html, 'lxml')
    base_url = link_base(soup, base_url)
    imgs = {}  # a dict for its order, without doubles
    for img in soup.find_all('img'):
        if len(imgs) >= MAX_IMAGES:
            break
        src = img.get('src')
        if not src:
            continue
        try:
            imgs[urljoin(base_url, src)] = True
        except ValueError:
            continue  # "http://[x": it used to end the crawl of the whole site
    return list(imgs)

# Above this many lines, old and new together, compute_diff takes the quick way.
MAX_DIFF_LINES = 4000


def _take(lines, counts):
    """The lines counted in counts, in the order they come in."""
    taken = []
    for line in lines:
        if counts[line] > 0:
            counts[line] -= 1
            taken.append(line)
    return taken


def compute_diff(old_text: str, new_text: str) -> (str, str):
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    if len(old_lines) + len(new_lines) > MAX_DIFF_LINES:
        # difflib took a minute on a price list of 8,000 rows. Comparing counts of
        # each line gives the same answer, except that a moved line is not shown.
        gone, came = Counter(old_lines), Counter(new_lines)
        gone, came = gone - came, came - gone
        return '\n'.join(_take(new_lines, came)), '\n'.join(_take(old_lines, gone))
    diff = list(difflib.unified_diff(old_lines, new_lines, lineterm=''))
    added = []
    removed = []
    # Skip the two '---'/'+++' file headers by position. Skipping by prefix also
    # dropped real lines that start with '++' or '--', such as "++ New offer ++".
    for line in diff[2:]:
        if line.startswith('+'):
            added.append(line[1:])
        elif line.startswith('-'):
            removed.append(line[1:])
    return '\n'.join(added), '\n'.join(removed)


def is_same_site(netloc: str, root_netloc: str) -> bool:
    """True when netloc is root_netloc or a subdomain of it. A leading "www." on
    the root does not count: www.example.com covers example.com too.

    A plain endswith() lets "notexample.com" pass against "example.com", so the
    subdomain arm needs the leading dot.
    """
    netloc = (netloc or '').lower()
    root_netloc = (root_netloc or '').lower().removeprefix('www.')
    return netloc == root_netloc or netloc.endswith('.' + root_netloc)


def is_site_url(url: str, root_netloc: str) -> bool:
    """True for an http(s) address on the site. A browser reads "\\" as "/", so
    "http://127.0.0.1\\.example.com" is 127.0.0.1 and not a part of example.com;
    a file:// link had this machine's own files stored as pages."""
    p = urlparse(url)
    return p.scheme in ('http', 'https') and '\\' not in p.netloc and is_same_site(p.netloc, root_netloc)
