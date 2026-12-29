"""The signed record of a stored version.

A signature over the text alone proves nothing about where or when it was seen:
the same signature fits the same text on any page at any time. So the signature
covers a small JSON envelope naming the page URL, the time, the SHA-256 of the
text and of the image list, and the hash of the previous version's envelope. That last field chains a
page's versions: editing, dropping or reordering one breaks every later link.
"""
import json
from . import crypto_asym, db, merkle, utils

BATCH = 500  # versions verify_all reads at a time


def build(url, archived_at, content_hash, image_urls, prev):
    """The exact text that is signed and stored. image_urls is a list, prev is the previous version's
    content_hash_chain, None for the first version of a page."""
    return json.dumps({'v': 1, 'url': url, 'archived_at': archived_at, 'content_hash': content_hash,
                       'images_hash': utils.hash_text(json.dumps(image_urls)), 'prev': prev},
                      sort_keys=True, separators=(',', ':'))


def check_version(row, url, prev_row, allow_unsigned=False):
    """(problems, signed) for one PageVersions row. prev_row is the version of
    the same page stored just before it, or None. No signature is a problem unless
    allowed: hashes can be recomputed by whoever edits a row, a signature cannot."""
    problems = []
    if utils.hash_text(row['content_text'] or '') != row['content_hash']:
        problems.append('text does not match its stored hash')
    if row['envelope']:
        prev = prev_row['content_hash_chain'] if prev_row else None
        try:
            images = json.loads(row['image_urls'] or '[]')
        except ValueError:
            images = None
        if row['envelope'] != build(url, row['archived_at'], row['content_hash'], images, prev):
            problems.append('url, time, hash, images or previous version differ from the signed record')
        if utils.hash_text(row['envelope']) != row['content_hash_chain']:
            problems.append('chain hash does not match the signed record')
        signed_text = row['envelope']
    else:
        # Stored before envelopes existed: the signature covers the text only.
        if prev_row and prev_row['envelope']:
            problems.append('signed record is missing')
        leaves = [prev_row['content_hash'] or ''] if prev_row else []
        root = merkle.merkle_root([h.encode('utf-8') for h in leaves + [row['content_hash'] or '']]).hex()
        # Signing and chaining came together, so a signed row always has a chain hash.
        if row['content_hash_chain'] != root and (row['content_hash_chain'] or row['signature']):
            problems.append('chain hash does not match the previous version')
        signed_text = row['content_text'] or ''
        if signed_text.startswith('{"archived_at":') and '"content_hash":' in signed_text:
            # A signed record moved into the text column would pass with its own signature.
            problems.append('text is a signed record, not a page')
    if not row['signature']:
        if not allow_unsigned:
            problems.append('not signed')
    elif not crypto_asym.verify_bytes(signed_text.encode('utf-8'), row['signature']):
        problems.append('signature does not match this key')
    return problems, bool(row['signature'])


def verify_all(site_id=None, allow_unsigned=False):
    """Check every stored version. Returns (counts, failures): counts has
    'checked', 'unsigned' and 'text_only' (signed before envelopes existed);
    failures is a list of (version_id, url, [problems])."""
    counts = {'checked': 0, 'unsigned': 0, 'text_only': 0}
    failures = []
    where, params = (' AND pv.site_id=?', (site_id,)) if site_id is not None else ('', ())
    prev = {}  # page_id -> what the page's next version is checked against
    last_id = None  # not 0: rows given an id below 1 went unchecked
    while True:
        # In batches: one long read locked out a crawl that wanted to store something.
        conn = db.get_conn()
        rows = conn.execute('SELECT pv.*, p.url FROM PageVersions pv LEFT JOIN Pages p ON p.id=pv.page_id'
                            ' WHERE ' + ('1' if last_id is None else 'pv.id>%d' % last_id) + where + ' ORDER BY pv.id LIMIT ?', (*params, BATCH)).fetchall()
        conn.close()
        if not rows:
            return counts, failures
        last_id = rows[-1]['id']
        for row in rows:
            problems, signed = check_version(row, row['url'], prev.get(row['page_id']), allow_unsigned)
            counts['checked'] += 1
            if not signed:
                counts['unsigned'] += 1
            elif not row['envelope']:
                counts['text_only'] += 1
            if problems:
                failures.append((row['id'], row['url'], problems))
            prev[row['page_id']] = {k: row[k] for k in ('content_hash', 'content_hash_chain', 'envelope')}
