"""The signed record of a stored version.

A signature over the text alone proves nothing about where or when it was seen:
the same signature fits the same text on any page at any time. So the signature
covers a small JSON envelope naming the page URL, the time, the SHA-256 of the
text, and the hash of the previous version's envelope. That last field chains a
page's versions: editing, dropping or reordering one breaks every later link.
"""
import json
from . import crypto_asym, db, merkle, utils


def build(url, archived_at, content_hash, prev):
    """The exact text that is signed and stored. prev is the previous version's
    content_hash_chain, None for the first version of a page."""
    return json.dumps({'v': 1, 'url': url, 'archived_at': archived_at, 'content_hash': content_hash, 'prev': prev},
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
        if row['envelope'] != build(url, row['archived_at'], row['content_hash'], prev):
            problems.append('url, time, hash or previous version differ from the signed record')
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
    conn = db.get_conn()
    where, params = (' WHERE pv.site_id=?', (site_id,)) if site_id is not None else ('', ())
    prev_row = None
    for row in conn.execute('SELECT pv.*, p.url FROM PageVersions pv LEFT JOIN Pages p ON p.id=pv.page_id'
                            + where + ' ORDER BY pv.page_id, pv.id', params):
        if prev_row and prev_row['page_id'] != row['page_id']:
            prev_row = None
        problems, signed = check_version(row, row['url'], prev_row, allow_unsigned)
        counts['checked'] += 1
        if not signed:
            counts['unsigned'] += 1
        elif not row['envelope']:
            counts['text_only'] += 1
        if problems:
            failures.append((row['id'], row['url'], problems))
        prev_row = row
    conn.close()
    return counts, failures
