import difflib
import re
import string
from collections import Counter
from urllib.parse import urldefrag, urlparse, urljoin, urlunparse, parse_qsl, quote, urlencode
import hashlib
import idna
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

def ascii_host(netloc: str) -> str:
    """netloc in lower case, "münchen.de" as the "xn--mnchen-3ya.de" that a server
    puts in its links and redirects."""
    netloc = netloc.lower()
    if netloc.isascii():
        return netloc
    host, colon, port = netloc.partition(':')
    try:
        return idna.encode(host, uts46=True).decode('ascii') + colon + port
    except idna.IDNAError:
        return netloc


def normalize_url(url: str, root_netloc: str) -> str:
    p = urlparse(url)
    scheme = p.scheme or 'https'
    netloc = ascii_host(p.netloc)
    # /caf%c3%a9, /caf%C3%A9 and /café are one address.
    path = re.sub('%[0-9a-fA-F]{2}', lambda m: m[0].upper(), quote(p.path, safe=string.punctuation)) or '/'
    # drop tracking params
    # surrogateescape keeps bytes that are no UTF-8: ?tag=%EA and ?tag=%E8 are two pages.
    qs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True, errors='surrogateescape') if not TRACKING_PARAMS.match(k)
          and not (k.lower() == 'sid' and re.fullmatch('[0-9a-f]{32}', v))]  # phpBB: new on every visit
    query = urlencode(qs, errors='surrogateescape')
    # enforce same domain, treating the scheme's default port as equivalent to no port
    default_port = {'http': ':80', 'https': ':443'}.get(scheme)
    netloc_cmp = netloc[:-len(default_port)] if default_port and netloc.endswith(default_port) else netloc
    root_cmp = root_netloc[:-len(default_port)] if default_port and root_netloc.endswith(default_port) else root_netloc
    # Fold only "www." into the root host. Folding every subdomain gave
    # blog.example.com/about and example.com/about one normalized_url, and the
    # unique key on it dropped the second page.
    if netloc_cmp.removeprefix('www.') == ascii_host(root_cmp).removeprefix('www.'):
        netloc = root_netloc
    return urlunparse((scheme, netloc, path.rstrip('/') or '/', '', query, ''))

def same_address(a: str, b: str, root_netloc: str) -> bool:
    """True when two addresses are one page, http:// or https://."""
    return urlparse(normalize_url(a, root_netloc))[1:] == urlparse(normalize_url(b, root_netloc))[1:]

def extract_readable_text(html: str) -> str:
    try:
        # A tag with many thousands of attributes keeps the parser below busy for
        # minutes, and the rest of the crawl waiting. This one is quick at it.
        page = BeautifulSoup(html, 'lxml')
        crowded = [tag for tag in page.find_all(True) if len(tag.attrs) > 1000]
        for tag in crowded:
            tag.attrs = {}
        doc = Document(str(page) if crowded else html)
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

HIDDEN, END = object(), object()


def _is_hidden(tag):
    return tag.has_attr('hidden') or re.search(r'(^|;)\s*display\s*:\s*none', tag.get('style') or '', re.I) is not None


def check_user_agent(user_agent: str):
    """A user agent trimmed, None when blank. Raises ValueError when it cannot go
    out as an HTTP header: requests then raised on every fetch for the site."""
    user_agent = (user_agent or '').strip() or None
    if user_agent and not all(32 <= ord(c) < 256 and c != '\x7f' for c in user_agent):
        raise ValueError('User agent must be one line of plain characters')
    return user_agent


def check_selector(selector: str):
    """A CSS selector trimmed, None when blank. Raises ValueError when it is not one."""
    selector = ' '.join((selector or '').split())  # a line break is lost in the edit form
    if not selector:
        return None
    try:
        soupsieve.compile(selector)
    except (soupsieve.SelectorSyntaxError, NotImplementedError) as e:  # the second: p::text
        raise ValueError('%s: %s' % (selector, str(e).splitlines()[0])) from e
    return selector


def extract_page_text(html: str, selector: str = None, mark_hidden: bool = True) -> str:
    """All the text of a page, menus aside, one line per block or table row.
    With a CSS selector, only the text inside the elements it matches.

    Text the page hides is kept as "[hidden: ...]": a closed tab can hold the price,
    and "Sold out" shown in place of "In stock" is a change too. Without mark_hidden
    it is kept as if it were shown.

    extract_readable_text keeps only the main article and can drop a price table
    or an opening-hours box whole, so a change there was never noticed."""
    soup = BeautifulSoup(html, 'lxml')
    out = []
    hidden_from = None  # where in out the hidden text being read starts
    ended = False  # an inline tag has just ended
    # A stack, not recursion: broken pages nest deeper than Python allows. Strings
    # on it are separators to write once the tag before them is done, None ends
    # hidden text.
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
                hidden = mark_hidden and (_is_hidden(m) or any(_is_hidden(parent) for parent in m.parents))
                if hidden:
                    stack.append((None, False))
                stack.extend((child, in_pre) for child in reversed(m.contents))
                if hidden:
                    stack.append((HIDDEN, False))
    while stack:
        node, in_pre = stack.pop()
        if node is HIDDEN:
            hidden_from = len(out)
        elif node is None:
            text = ''.join(out[hidden_from:])
            # Line by line, so that an ignore pattern can match a line of it.
            out[hidden_from:] = [re.sub(r'\S.*\S|\S', lambda m: '[hidden: %s]' % m[0], line) + '\n'
                                 for line in text.splitlines()]
            if out[hidden_from:] and not text.endswith('\n'):
                out[-1] = out[-1][:-1]
            hidden_from = None
        elif type(node) is NavigableString:
            # Line breaks in the source are only spaces on screen, except in <pre>.
            out.append(node if in_pre else re.sub(r'\s+', ' ', node))
            ended = False
        elif node is END:
            ended = True
        elif type(node) is str:
            out.append(node)
        elif isinstance(node, Tag) and node.name not in UNSEEN_TAGS:
            if mark_hidden and hidden_from is None and _is_hidden(node):
                hidden_from = len(out)
                stack.append((None, False))
            if ended and not in_pre:
                # <span>Oak table</span><span>In stock</span>: apart on screen, by its styles.
                out.append(' ')
            ended = False
            if node.name in BLOCK_TAGS:
                out.append('\n')
                stack.append(('\n', False))
            elif node.name in SPACED_TAGS:
                stack.append((' ', False))
            elif node.contents:
                stack.append((END, False))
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


def _plain_letters(line):
    return ''.join(c for c in line if c.isascii() and not c.isspace())


# What a page was written in, and what an older version took it for.
MISREAD = [(wrong, 'utf-8') for wrong in ('cp1252', 'latin-1', 'cp1254', 'mac_roman')] + [('latin-1', 'cp1252')]


def read_right(old: str, new: str) -> str:
    """old, a text stored by a version that misread some letters ("Â£5" for "£5"),
    with them put right. Any wrong guess left the plain letters alone, so a line of
    new with the same ones is that line."""
    lines = dict.fromkeys(new.splitlines())
    known = {}
    for line in lines:
        plain = _plain_letters(line)
        # Not in Russian or Japanese: there only the digits would be compared.
        if plain and 2 * len(plain) >= len(''.join(line.split())):
            known.setdefault(plain, line)
    out = []
    for line in old.splitlines():
        if not line.isascii() and line not in lines:
            guesses = []
            for wrong, right in MISREAD:
                try:
                    guesses.append(line.encode(wrong).decode(right))
                except UnicodeError:
                    pass
            exact = next((g for g in guesses if g in lines), None)
            line = exact or known.get(_plain_letters(line)) or (guesses[0] if guesses else line)
            if line == 'Â':
                continue  # was a no-break space, alone in its line
        out.append(line)
    return '\n'.join(out)


def drop_ignored(text: str, compiled: list) -> str:
    """text without what the patterns match, for comparing two versions. Lines
    left blank go too, so an ignored line that comes and goes is no change."""
    if not compiled:
        return text
    def cut(text):
        for rx in compiled:
            text = rx.sub('', text)
        return text
    # First what is inside a mark: "^We use cookies" has to match when hidden too.
    text = re.sub(r'^\[hidden: (.*)\]$', lambda m: '[hidden: %s]' % cut(m[1]), text, flags=re.MULTILINE)
    text = cut(text)
    # A cookie bar that is ignored must not leave its mark behind.
    text = re.sub(r'\[hidden:\s*(\]|$)', '', text, flags=re.MULTILINE)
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
        return urljoin(url, tag['href']) if tag and len(tag['href']) <= MAX_URL else url
    except ValueError:
        return url


def image_name(url: str) -> str:
    """An image's address without the ?v=123 of a file, which only defeats caches, and
    without http://, https:// and www.: a site that moves to https:// has no new images."""
    url = re.sub(r'^https?://(www\.)?', '', url)
    path = url.partition('?')[0]
    return path if re.search(r'\.(jpe?g|png|gif|webp|avif|svg|ico)$', path, re.I) else url


# The longest address worth keeping; servers refuse longer ones.
MAX_URL = 4000
# Images kept per page.
MAX_IMAGES = 2000


def extract_image_urls(html: str, base_url: str, lazy: bool = True) -> list:
    """The addresses of a page's images. With lazy also of those a script loads later,
    which have a placeholder or nothing in src."""
    soup = BeautifulSoup(html, 'lxml')
    base_url = link_base(soup, base_url)
    imgs = {}  # a dict for its order, without doubles
    for img in soup.find_all('img'):
        if len(imgs) >= MAX_IMAGES:
            break
        src = img.get('src') or ''
        if lazy and (not src or src.startswith('data:')):
            srcset = (img.get('data-srcset') or img.get('srcset') or '').split()
            src = img.get('data-src') or img.get('data-lazy-src') or img.get('data-original') or (srcset[0].rstrip(',') if srcset else '')
            if src.startswith('data:'):
                src = ''
        if not src:
            continue
        try:
            full = urljoin(base_url, src)
        except ValueError:
            continue  # "http://[x": it used to end the crawl of the whole site
        if len(full) <= MAX_URL:  # a data: picture of any size is not an address
            imgs[full] = True
    return list(imgs)

# Above this many lines, old and new together, compute_diff takes the quick way.
MAX_DIFF_LINES = 4000
# The same for pages that repeat a few lines over and over: pairs of equal lines.
MAX_DIFF_PAIRS = 200_000
# Up to this many added and removed lines, compute_diff looks for the shortest answer.
MAX_SHORTEST_DIFF = 400


def _take(lines, counts):
    """The lines counted in counts, in the order they come in."""
    taken = []
    for line in lines:
        if counts[line] > 0:
            counts[line] -= 1
            taken.append(line)
    return taken


def _shortest_diff(old, new):
    """(added, removed) lines, as few as possible (Myers' algorithm), or None when
    more than MAX_SHORTEST_DIFF differ.

    difflib goes for the longest run of equal lines. On a page that repeats itself
    ("In stock", "Add to cart") that run sat one card further, and one new price was
    shown as hundreds of lines."""
    start = 0
    while start < min(len(old), len(new)) and old[start] == new[start]:
        start += 1
    old, new = old[start:], new[start:]
    reach = {1: 0}  # diagonal (x - y) -> how far into old it got
    steps = []
    for d in range(MAX_SHORTEST_DIFF + 1):
        steps.append(dict(reach))
        for k in range(-d, d + 1, 2):
            down = k == -d or (k != d and reach[k - 1] < reach[k + 1])
            x = reach[k + 1] if down else reach[k - 1] + 1
            y = x - k
            while x < len(old) and y < len(new) and old[x] == new[y]:
                x, y = x + 1, y + 1
            reach[k] = x
            if x >= len(old) and y >= len(new):
                break
        else:
            continue
        break
    else:
        return None
    added, removed = [], []
    for d in range(d, 0, -1):  # walk back over the steps taken
        reach = steps[d]
        k = x - y
        if k == -d or (k != d and reach[k - 1] < reach[k + 1]):
            x = reach[k + 1]
            y = x - k - 1
            added.append(new[y])
        else:
            x = reach[k - 1]
            y = x - k + 1
            removed.append(old[x])
    return added[::-1], removed[::-1]


def compute_diff(old_text: str, new_text: str) -> (str, str):
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    if len(old_lines) + len(new_lines) <= MAX_DIFF_LINES:
        shortest = _shortest_diff(old_lines, new_lines)
        if shortest:
            return '\n'.join(shortest[0]), '\n'.join(shortest[1])
    gone, came = Counter(old_lines), Counter(new_lines)
    repeats = sum(n * came[line] for line, n in gone.items()) > MAX_DIFF_PAIRS
    if len(old_lines) + len(new_lines) > MAX_DIFF_LINES or (repeats and gone != came):
        # difflib took a minute on a price list of 8,000 rows. Comparing counts of
        # each line gives the same answer, except that a moved line is not shown.
        gone, came = gone - came, came - gone
        if not gone and not came:
            # Only the order is new: the first line that is another one says where.
            return next(((new, old) for old, new in zip(old_lines, new_lines) if old != new), ('', ''))
        return '\n'.join(_take(new_lines, came)), '\n'.join(_take(old_lines, gone))
    added = []
    removed = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=repeats).get_opcodes():
        if tag != 'equal':
            removed += old_lines[i1:i2]
            added += new_lines[j1:j2]
    return '\n'.join(added), '\n'.join(removed)


def is_same_site(netloc: str, root_netloc: str) -> bool:
    """True when netloc is root_netloc or a subdomain of it. A leading "www." on
    the root does not count: www.example.com covers example.com too.

    A plain endswith() lets "notexample.com" pass against "example.com", so the
    subdomain arm needs the leading dot.
    """
    netloc = ascii_host(netloc or '')
    root_netloc = ascii_host(root_netloc or '').removeprefix('www.')
    return netloc == root_netloc or netloc.endswith('.' + root_netloc)


def is_site_url(url: str, root_netloc: str) -> bool:
    """True for an http(s) address on the site. A browser reads "\\" as "/", so
    "http://127.0.0.1\\.example.com" is 127.0.0.1 and not a part of example.com;
    a file:// link had this machine's own files stored as pages."""
    if len(url) > MAX_URL:
        return False
    p = urlparse(url)
    return p.scheme in ('http', 'https') and '\\' not in p.netloc and is_same_site(p.netloc, root_netloc)
