import logging
import sqlite3
import json
from contextlib import contextmanager
import os
import re
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlparse

from . import utils

# .env.prod.example, install_service.sh and scripts/backup_db.sh all set or
# honour WPS_DB_PATH, but this module used to hardcode the repo-root path and
# never read the variable. An operator who set it in production got silently
# ignored, and backup_db.sh copied a file the application never wrote to.
logger = logging.getLogger(__name__)

DB_PATH = Path(os.environ.get('WPS_DB_PATH') or Path(__file__).resolve().parents[1] / "watcher.db")

def get_conn():
    # Wait up to 30 s for another process to finish writing, not the default 5.
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    # Per connection in SQLite; setting it only inside init_db left every other
    # connection with foreign keys and ON DELETE CASCADE off.
    conn.execute('PRAGMA foreign_keys=ON')
    return conn

@contextmanager
def writing():
    """A connection whose changes are all kept, or all dropped on an error. It is
    closed either way: left open after a failed commit, it kept the database locked."""
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def check_writable():
    """Raises sqlite3.OperationalError when the database is read-only: a crawl then
    stored nothing and still looked like a good one."""
    try:
        with writing() as conn:
            conn.execute('UPDATE Sites SET status=status WHERE 0')
    except sqlite3.OperationalError as e:
        if 'readonly' in str(e):
            raise


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = get_conn()
    cur = conn.cursor()
    cur.executescript("""
    PRAGMA foreign_keys=ON;
    CREATE TABLE IF NOT EXISTS Sites (
        id INTEGER PRIMARY KEY,
        root_url TEXT UNIQUE,
        normalized_root TEXT,
        active INTEGER DEFAULT 1,
        last_crawled TEXT,
        status TEXT,
        robots_txt TEXT,
        crawl_delay INTEGER DEFAULT 1,
        user_agent TEXT
    );
    CREATE TABLE IF NOT EXISTS Pages (
        id INTEGER PRIMARY KEY,
        site_id INTEGER,
        url TEXT,
        normalized_url TEXT,
        status TEXT,
        last_archived TEXT,
        UNIQUE(site_id, normalized_url),
        FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS PageVersions (
        id INTEGER PRIMARY KEY,
        site_id INTEGER,
        page_id INTEGER,
        archived_at TEXT,
        content_text TEXT,
        content_hash TEXT,
        archive_source TEXT,
        signature TEXT,
        content_hash_chain TEXT,
        witness_tx_id TEXT,
        image_urls TEXT,
        FOREIGN KEY(site_id) REFERENCES Sites(id),
        FOREIGN KEY(page_id) REFERENCES Pages(id)
    );
    CREATE TABLE IF NOT EXISTS Changes (
        id INTEGER PRIMARY KEY,
        page_version_old_id INTEGER,
        page_version_new_id INTEGER,
        added_text TEXT,
        removed_text TEXT,
        new_image_urls TEXT,
        detected_at TEXT,
        FOREIGN KEY(page_version_old_id) REFERENCES PageVersions(id),
        FOREIGN KEY(page_version_new_id) REFERENCES PageVersions(id)
    );
    """)
    # Create FTS5 virtual table for full-text search over PageVersions
    try:
        # include site_id and archived_at as unindexed columns to support faceting
        cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS PageVersionsFTS USING fts5(content_text, content_hash, site_id UNINDEXED, archived_at UNINDEXED, page_version_id UNINDEXED)")
    except Exception:
        # If FTS5 not available, ignore; searches will be limited
        pass
    conn.commit()
    conn.close()

    # perform simple migrations for older DBs: add columns if missing
    conn = get_conn()
    cur = conn.cursor()
    cols = [r[1] for r in cur.execute("PRAGMA table_info(Sites)").fetchall()]
    if 'user_agent' not in cols:
        try:
            cur.execute("ALTER TABLE Sites ADD COLUMN user_agent TEXT")
        except Exception:
            pass
    if 'ignore_patterns' not in cols:
        try:
            cur.execute("ALTER TABLE Sites ADD COLUMN ignore_patterns TEXT")
        except sqlite3.OperationalError:
            pass  # another process added it first
    if 'use_browser' not in cols:
        try:
            cur.execute("ALTER TABLE Sites ADD COLUMN use_browser INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # another process added it first
    if 'css_selector' not in cols:
        try:
            cur.execute("ALTER TABLE Sites ADD COLUMN css_selector TEXT")
        except sqlite3.OperationalError:
            pass  # another process added it first
    if 'whole_page' not in cols:
        # 0 for sites added before it existed: switching their text would show up
        # as a change on every page. add_site sets it for new ones.
        try:
            cur.execute("ALTER TABLE Sites ADD COLUMN whole_page INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # another process added it first
    if 'discover' not in cols:
        # 0: watch only the page given to add-site, do not look for others.
        try:
            cur.execute("ALTER TABLE Sites ADD COLUMN discover INTEGER DEFAULT 1")
        except sqlite3.OperationalError:
            pass  # another process added it first
    page_cols = [r[1] for r in cur.execute("PRAGMA table_info(Pages)").fetchall()]
    # last_checked: when a crawl last tried the page, whatever came of it, or found it.
    # typed: given to add-site, so kept even while it answers 404.
    for col in ('etag', 'last_modified', 'last_checked', 'typed'):
        if col not in page_cols:
            try:
                cur.execute("ALTER TABLE Pages ADD COLUMN %s TEXT" % col)
            except sqlite3.OperationalError:
                pass  # another process added it first
    conn.commit()
    _complete_roots(conn)
    _make_pages_unique_per_site(conn)
    _respell_page_keys(conn)
    # ensure PageVersions has archive_source column
    pv_cols = [r[1] for r in cur.execute("PRAGMA table_info(PageVersions)").fetchall()]
    if 'archive_source' not in pv_cols:
        try:
            cur.execute("ALTER TABLE PageVersions ADD COLUMN archive_source TEXT")
        except Exception:
            pass
    if 'signature' not in pv_cols:
        try:
            cur.execute("ALTER TABLE PageVersions ADD COLUMN signature TEXT")
        except Exception:
            pass
    if 'content_hash_chain' not in pv_cols:
        try:
            cur.execute("ALTER TABLE PageVersions ADD COLUMN content_hash_chain TEXT")
        except Exception:
            pass
    if 'witness_tx_id' not in pv_cols:
        try:
            cur.execute("ALTER TABLE PageVersions ADD COLUMN witness_tx_id TEXT")
        except Exception:
            pass
    # add proof_path and proof_verified for storing proof artifacts
    if 'proof_path' not in pv_cols:
        try:
            cur.execute("ALTER TABLE PageVersions ADD COLUMN proof_path TEXT")
        except Exception:
            pass
    if 'proof_verified' not in pv_cols:
        try:
            cur.execute("ALTER TABLE PageVersions ADD COLUMN proof_verified INTEGER DEFAULT 0")
        except Exception:
            pass
    if 'envelope' not in pv_cols:
        try:
            cur.execute("ALTER TABLE PageVersions ADD COLUMN envelope TEXT")
        except sqlite3.OperationalError:
            pass  # another process added it first
    # read_as: the site's reading_settings at the time. read_from: the address a
    # redirect led to, '' for none. Both NULL on rows from before.
    for col in ('read_as', 'read_from'):
        if col not in pv_cols:
            try:
                cur.execute("ALTER TABLE PageVersions ADD COLUMN %s TEXT" % col)
            except sqlite3.OperationalError:
                pass  # another process added it first
    # add cultural significance and preservation metrics tables
    try:
        cur.execute("ALTER TABLE Sites ADD COLUMN cultural_significance_score REAL DEFAULT 0.0")
    except Exception:
        pass
    try:
        cur.executescript('''
        CREATE TABLE IF NOT EXISTS PreservationMetrics (
            id INTEGER PRIMARY KEY,
            site_id INTEGER,
            knowledge_survival_rate REAL,
            recorded_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS MerkleForest (
            id INTEGER PRIMARY KEY,
            site_id INTEGER,
            tree_root TEXT,
            tree_blob TEXT,
            last_updated TEXT,
            FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS KnowledgeNodes (
            id INTEGER PRIMARY KEY,
            node_hash TEXT UNIQUE,
            payload TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        ''')
    except Exception:
        pass
    # Every crawled page looks up its latest version, and the UI lists a site's
    # pages, so both used to scan the whole table.
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pageversions_page ON PageVersions(page_id, archived_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pageversions_page_id ON PageVersions(page_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pages_site ON Pages(site_id)")
    # Without these, each version remove_site deletes read all of Changes: minutes, locked.
    cur.execute("CREATE INDEX IF NOT EXISTS idx_changes_old ON Changes(page_version_old_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_changes_new ON Changes(page_version_new_id)")
    # Webhook calls that failed, waiting for the next crawl.
    cur.execute("CREATE TABLE IF NOT EXISTS WebhookQueue (id INTEGER PRIMARY KEY, body TEXT, queued_at TEXT)")
    # crisis status table for emergency mode
    try:
        cur.executescript('''
        CREATE TABLE IF NOT EXISTS CrisisStatus (
            id INTEGER PRIMARY KEY,
            active INTEGER DEFAULT 0,
            activated_at TEXT,
            note TEXT
        );
        ''')
    except Exception:
        pass
    try:
        cur.executescript('''
        CREATE TABLE IF NOT EXISTS MerkleDeltas (
            id INTEGER PRIMARY KEY,
            site_id INTEGER,
            delta_json TEXT,
            signature TEXT,
            sequence INTEGER DEFAULT 0,
            signer_did TEXT,
            lamport INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
        );
        ''')
    except Exception:
        pass
    conn.commit()
    conn.close()

def _pages_unique_on_url_alone(conn):
    for idx in conn.execute("PRAGMA index_list(Pages)").fetchall():
        if idx['unique'] and [c['name'] for c in conn.execute('PRAGMA index_info("%s")' % idx['name'])] == ['normalized_url']:
            return True
    return False


def _complete_roots(conn):
    """"example.com" typed without its http:// was stored as "example.com" or as a bare
    "https://", and such a site was never crawled."""
    for site_id, url in conn.execute("SELECT id, root_url FROM Sites WHERE normalized_root IS NULL OR normalized_root NOT LIKE '%://_%'").fetchall():
        try:
            conn.execute('UPDATE Sites SET normalized_root=? WHERE id=?', (utils.normalize_root(utils.clean_site_url(url or '')), site_id))
            conn.execute("DELETE FROM Pages WHERE site_id=? AND url NOT LIKE '%://_%' AND id NOT IN (SELECT page_id FROM PageVersions)", (site_id,))
        except ValueError:
            pass  # no address to repair it from
    # "https://www.a.com" was stored as "https://a.com", where some sites do not answer.
    for site_id, url, root in conn.execute('SELECT id, root_url, normalized_root FROM Sites WHERE discover=1'
                                           ' AND NOT EXISTS (SELECT 1 FROM Pages p JOIN PageVersions v ON v.page_id=p.id WHERE p.site_id=Sites.id)').fetchall():
        if url and root and utils.normalize_root(url) == root.replace('://', '://www.', 1):
            conn.execute('UPDATE Sites SET normalized_root=? WHERE id=?', (utils.normalize_root(url), site_id))
            conn.execute('DELETE FROM Pages WHERE site_id=?', (site_id,))
    conn.commit()


def _merge_double_sites(conn):
    """Adding https://a.com and https://a.com/menu made two sites of one. Each page
    belonged to only one of them; from here on both would watch, and report, all of
    them. The one with the most history gets the pages of the other, which is turned off."""
    first = {}
    for site_id, root in conn.execute('SELECT s.id, s.normalized_root FROM Sites s WHERE s.active=1 ORDER BY'
                                      ' (SELECT COUNT(*) FROM PageVersions v WHERE v.site_id=s.id) DESC,'
                                      ' (SELECT COUNT(*) FROM Pages p WHERE p.site_id=s.id) DESC, s.id').fetchall():
        host = (root or '').rpartition('://')[2].removeprefix('www.')
        if host and first.setdefault(host, site_id) != site_id:
            conn.execute('UPDATE Pages SET site_id=? WHERE site_id=?', (first[host], site_id))
            conn.execute('UPDATE PageVersions SET site_id=? WHERE site_id=?', (first[host], site_id))
            conn.execute('UPDATE Sites SET active=0 WHERE id=?', (site_id,))


def _make_pages_unique_per_site(conn):
    """Older databases had normalized_url unique across every site, so when two
    watches overlapped (example.com and blog.example.com) the second one silently
    lost the shared pages. SQLite cannot drop a constraint, so rebuild the table,
    keeping every id. All or nothing: a failure leaves the old table as it was."""
    if not _pages_unique_on_url_alone(conn):
        return
    # Dropping the old table with foreign keys on would delete or orphan versions.
    # The pragma is ignored inside a transaction, so it goes first.
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        conn.execute('BEGIN IMMEDIATE')
        # Another process may have rebuilt it while this one waited for the lock.
        if _pages_unique_on_url_alone(conn):
            _merge_double_sites(conn)
            cols = 'id, site_id, url, normalized_url, status, last_archived, etag, last_modified, last_checked, typed'
            conn.execute("""CREATE TABLE Pages_new (
                id INTEGER PRIMARY KEY,
                site_id INTEGER,
                url TEXT,
                normalized_url TEXT,
                status TEXT,
                last_archived TEXT,
                etag TEXT,
                last_modified TEXT,
                last_checked TEXT,
                typed TEXT,
                UNIQUE(site_id, normalized_url),
                FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE
            )""")
            conn.execute('INSERT INTO Pages_new (%s) SELECT %s FROM Pages' % (cols, cols))
            # Keys from when blog.example.com counted as example.com: that page held
            # the homepage's key, so the homepage itself was never watched.
            for page_id, url, key, root in conn.execute(
                    'SELECT p.id, p.url, p.normalized_url, s.normalized_root FROM Pages p JOIN Sites s ON s.id=p.site_id').fetchall():
                try:
                    right = utils.normalize_url(url, urlparse(root).netloc)
                except (ValueError, TypeError, AttributeError):
                    continue
                if right != key:
                    conn.execute('UPDATE OR IGNORE Pages_new SET normalized_url=? WHERE id=?', (right, page_id))
            conn.execute('DROP TABLE Pages')
            conn.execute('ALTER TABLE Pages_new RENAME TO Pages')
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


def _respell_page_keys(conn):
    """Keys from before normalize_url wrote %c3%a9 and é as %C3%A9, and kept ?tag=%EA."""
    odd = conn.execute("SELECT p.id, p.url, s.normalized_root FROM Pages p JOIN Sites s ON s.id=p.site_id"
                       " WHERE p.normalized_url GLOB '*%[0-9a-f][a-f]*' OR p.normalized_url GLOB '*%[a-f][0-9]*'"
                       " OR p.normalized_url GLOB '*[^!-~]*'"
                       " OR p.normalized_url LIKE '%\\%EF\\%BF\\%BD%' ESCAPE '\\'").fetchall()
    for page_id, url, root in odd:
        try:
            key = utils.normalize_url(url, urlparse(root).netloc)
        except (ValueError, TypeError, AttributeError):
            continue
        conn.execute('UPDATE OR IGNORE Pages SET normalized_url=? WHERE id=? AND normalized_url!=?', (key, page_id, key))
    conn.commit()


def site_name(site):
    """What to call a Sites row: the page's address when only one page is watched."""
    return site['normalized_root'] if site['discover'] else site['root_url']


def is_site(site_id):
    conn = get_conn()
    known = conn.execute('SELECT 1 FROM Sites WHERE id=?', (site_id,)).fetchone()
    conn.close()
    return known is not None


def add_site(root_url, normalized_root, user_agent=None, discover=True, css_selector=None, use_browser=False, replace=True):
    """The id of the site, a new one or the one already watched. An address
    that was never read gives way to this one; without replace only www. may differ."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        row = None
        if discover:
            # "https://a.com", "https://a.com/", "http://a.com" and "https://www.a.com" are one site.
            host = normalized_root.partition('://')[2].removeprefix('www.')
            row = cur.execute("SELECT id, normalized_root FROM Sites WHERE discover=1 AND normalized_root IN (?, ?, ?, ?)"
                              " ORDER BY active DESC, normalized_root=? DESC, id",
                              (*(s + w + host for s in ('https://', 'http://') for w in ('', 'www.')), normalized_root)).fetchone()
        if row is None:
            twin = root_url.replace('http', 'https', 1) if root_url.startswith('http:') else root_url.replace('https', 'http', 1)
            row = cur.execute("SELECT id, discover, normalized_root FROM Sites WHERE root_url IN (?, ?) ORDER BY root_url=? DESC",
                              (root_url, twin, root_url)).fetchone()
            if row and bool(row['discover']) != discover:
                raise ValueError('%s is already watched as site %s (%s); remove that one first' % (
                    root_url, row['id'], 'the whole site' if row['discover'] else 'only that page'))
        if row:
            site_id = row['id']
            same_scheme = row['normalized_root'].partition('://')[0] == normalized_root.partition('://')[0]
            if (replace or same_scheme) and row['normalized_root'] != normalized_root and not (
                    cur.execute("SELECT 1 FROM PageVersions WHERE site_id=?", (site_id,)).fetchone()
                    or cur.execute("SELECT 1 FROM Sites WHERE root_url=? AND id!=?", (root_url, site_id)).fetchone()):
                # Nothing was ever read there: the first address was the wrong one, say
                # https:// for a site that only answers on http://.
                cur.execute("UPDATE Sites SET root_url=?, normalized_root=? WHERE id=?", (root_url, normalized_root, site_id))
                typed = cur.execute("SELECT url FROM Pages WHERE site_id=? AND typed", (site_id,)).fetchall()
                cur.execute("DELETE FROM Pages WHERE site_id=?", (site_id,))
                for page in typed:
                    path = page['url'].partition('//' + urlparse(page['url']).netloc)[2].removeprefix('/')
                    if path:
                        url = normalized_root + '/' + path
                        cur.execute("INSERT OR IGNORE INTO Pages (site_id, url, normalized_url, status, typed) VALUES (?, ?, ?, 'pending', 1)",
                                    (site_id, url, utils.normalize_url(url, urlparse(normalized_root).netloc)))
        else:
            cur.execute("INSERT INTO Sites (root_url, normalized_root, active, status, whole_page, discover) VALUES (?, ?, 1, 'ok', 1, ?)",
                        (root_url, normalized_root, int(discover)))
            site_id = cur.lastrowid
        if user_agent:
            cur.execute("UPDATE Sites SET user_agent=? WHERE id=?", (user_agent, site_id))
        now = cur.execute("SELECT * FROM Sites WHERE id=?", (site_id,)).fetchone()
        if (use_browser and not now['use_browser']) or (css_selector and css_selector != now['css_selector']):
            read_pages_anew(cur, now)
        if use_browser:
            cur.execute("UPDATE Sites SET use_browser=1 WHERE id=?", (site_id,))
        if css_selector:
            cur.execute("UPDATE Sites SET css_selector=? WHERE id=?", (css_selector, site_id))
        conn.commit()
        return site_id
    finally:
        conn.close()


def reading_settings(site):
    """What decides which text is taken from a site's pages, as stored in read_as.
    Two versions read differently differ without the page having changed."""
    return json.dumps([site['css_selector'], site['whole_page'], site['use_browser']])


def read_pages_anew(cur, old_site):
    """After a change to how the pages of old_site (its row from before) are read."""
    # An old ETag would answer "not modified".
    cur.execute("UPDATE Pages SET etag=NULL, last_modified=NULL WHERE site_id=?", (old_site['id'],))
    cur.execute("UPDATE PageVersions SET read_as=? WHERE site_id=? AND read_as IS NULL", (reading_settings(old_site), old_site['id']))


def set_read(version_id, read_as, read_from):
    with writing() as conn:
        conn.execute("UPDATE PageVersions SET read_as=?, read_from=? WHERE id=?", (read_as, read_from, version_id))


def remove_site(site_id, root_url=None):
    """Delete a site with its pages, versions, changes and search rows. Returns
    (pages, versions) deleted, or None when the site with that id is not root_url:
    ids are used again, and another one can have it since the question was asked."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute('BEGIN IMMEDIATE')
        if root_url is not None and not cur.execute('SELECT 1 FROM Sites WHERE id=? AND root_url=?', (site_id, root_url)).fetchone():
            conn.rollback()
            return None
        versions = "(SELECT id FROM PageVersions WHERE site_id=?)"
        cur.execute("DELETE FROM Changes WHERE page_version_new_id IN %s OR page_version_old_id IN %s" % (versions, versions), (site_id, site_id))
        try:
            cur.execute("DELETE FROM PageVersionsFTS WHERE rowid IN %s" % versions, (site_id,))
        except sqlite3.OperationalError:
            pass  # no FTS5
        n_versions = cur.execute("DELETE FROM PageVersions WHERE site_id=?", (site_id,)).rowcount
        n_pages = cur.execute("DELETE FROM Pages WHERE site_id=?", (site_id,)).rowcount
        cur.execute("DELETE FROM Sites WHERE id=?", (site_id,))
        for row in cur.execute('SELECT id, body FROM WebhookQueue').fetchall():
            if json.loads(row['body']).get('site_id') == site_id:
                cur.execute('DELETE FROM WebhookQueue WHERE id=?', (row['id'],))
        conn.commit()
        try:
            conn.execute("INSERT INTO PageVersionsFTS(PageVersionsFTS) VALUES('optimize')")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # no FTS5
        try:
            # Deleted text stays readable in the file until its space is used again.
            conn.execute('VACUUM')
        except sqlite3.OperationalError as e:
            logger.warning('The site is removed, but its text may still be in the free space of the database: %s', e)
        return n_pages, n_versions
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def find_page(site_id, normalized_url):
    """The page with this address or None. http:// and https:// are one page: a site
    added as http:// that links to itself with https:// was stored, and reported, twice."""
    scheme, _, rest = normalized_url.partition('://')
    twin = {'http': 'https', 'https': 'http'}.get(scheme, scheme) + '://' + rest
    conn = get_conn()
    row = conn.execute("SELECT * FROM Pages WHERE site_id=? AND normalized_url IN (?, ?) ORDER BY normalized_url=? DESC",
                       (site_id, normalized_url, twin, normalized_url)).fetchone()
    conn.close()
    return row


def upsert_page(site_id, url, normalized_url):
    known = find_page(site_id, normalized_url)
    if known:
        return known['id']
    with writing() as conn:
        # A new page waits its turn behind the known ones: put first, the new pages of a
        # busy site took all of each crawl's time, and the known ones were never read again.
        conn.execute("INSERT OR IGNORE INTO Pages (site_id, url, normalized_url, status, last_checked) VALUES (?, ?, ?, 'pending', ?)",
                     (site_id, url, normalized_url, datetime.now(timezone.utc).replace(tzinfo=None).isoformat()))
        row = conn.execute("SELECT id FROM Pages WHERE site_id=? AND normalized_url=?", (site_id, normalized_url)).fetchone()
    return row[0]


def try_other_addresses(site_id, found):
    """/about and /about/ are one page. When the address stored for it is gone and the
    site lists another, found[page id], the next request goes there: after a rebuild
    the page was lost for good."""
    conn = get_conn()
    gone = conn.execute("SELECT id, url FROM Pages WHERE site_id=? AND status LIKE 'gone%'", (site_id,)).fetchall()
    conn.close()
    for page in gone:
        scheme = page['url'].partition(':')[0]
        other = next((u for u in found.get(page['id'], ()) if u != page['url'] and u.partition(':')[0] == scheme), None)
        if other:
            with writing() as conn:
                conn.execute('UPDATE Pages SET url=?, etag=NULL, last_modified=NULL WHERE id=?', (other, page['id']))


def set_page_status(page_id, status, event=None, checked=None):
    """Record why a page was not read in this crawl, e.g. 'gone (404)', and queue
    event, if given, for the webhook. A gone page stays gone through a crawl that
    could not look, or it would be reported gone again after it.
    checked: the time to store as last_checked instead of now."""
    keep = "status LIKE 'gone%' OR status LIKE 'redirects to%'" if status.startswith(('failed', 'blocked')) else '0'
    with writing() as conn:
        conn.execute("UPDATE Pages SET status=CASE WHEN %s THEN status ELSE ? END, last_checked=? WHERE id=?" % keep,
                     (status, checked or datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), page_id))
        if event:
            _queue_webhook(conn, event)


def forget_page(page_id):
    """Delete a page nothing was ever stored for."""
    with writing() as conn:
        conn.execute("DELETE FROM Pages WHERE id=? AND NOT EXISTS (SELECT 1 FROM PageVersions WHERE page_id=?)", (page_id, page_id))


def mark_page_archived(page_id, archived_at, validators=None):
    """validators: (etag, last_modified) from the server's last 200, sent back on
    the next fetch as If-None-Match / If-Modified-Since. Pass None to keep them."""
    with writing() as conn:
        conn.execute("UPDATE Pages SET last_archived=?, last_checked=?, status='archived' WHERE id=?", (archived_at, archived_at, page_id))
        if validators is not None:
            conn.execute("UPDATE Pages SET etag=?, last_modified=? WHERE id=?", (*validators, page_id))

def _insert_version(cur, site_id, page_id, archived_at, content_text, content_hash, image_urls, signature=None, content_hash_chain=None, witness_tx_id=None, proof_path=None, proof_verified=0, envelope=None):
    cur.execute(
        "INSERT INTO PageVersions (site_id, page_id, archived_at, content_text, content_hash, archive_source, signature, content_hash_chain, image_urls, witness_tx_id, proof_path, proof_verified, envelope) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (site_id, page_id, archived_at, content_text, content_hash, None, signature, content_hash_chain, json.dumps(image_urls), witness_tx_id, proof_path, proof_verified, envelope))
    vid = cur.lastrowid
    # also insert into FTS index if available
    try:
        cur.execute("INSERT INTO PageVersionsFTS (rowid, content_text, content_hash, site_id, archived_at, page_version_id) VALUES (?, ?, ?, ?, ?, ?)", (vid, content_text, content_hash, site_id, archived_at, vid))
    except sqlite3.Error:
        # No FTS5, or a stale FTS row with this rowid: the version still counts. Not
        # when the disk is full: SQLite has then undone the version as well.
        if not cur.connection.in_transaction:
            raise
    return vid


def _insert_change(cur, old_vid, new_vid, added_text, removed_text, new_image_urls):
    cur.execute("INSERT INTO Changes (page_version_old_id, page_version_new_id, added_text, removed_text, new_image_urls, detected_at) VALUES (?, ?, ?, ?, ?, ?)",
                (old_vid, new_vid, added_text, removed_text, json.dumps(new_image_urls), datetime.now(timezone.utc).replace(tzinfo=None).isoformat()))


def insert_page_version(site_id, page_id, archived_at, content_text, content_hash, image_urls, signature=None, content_hash_chain=None, witness_tx_id=None, proof_path=None, proof_verified=0):
    with writing() as conn:
        return _insert_version(conn.cursor(), site_id, page_id, archived_at, content_text, content_hash, image_urls, signature, content_hash_chain, witness_tx_id, proof_path, proof_verified)


def insert_version_with_change(site_id, page_id, archived_at, content_text, content_hash, image_urls, signature=None, content_hash_chain=None, change=None, envelope=None, prev_vid=None, read_as=None, read_from=None, event=None):
    """Store a version, its search row and, when `change` = (old_vid, added, removed,
    new_image_urls) is given, its Changes row in one transaction. Committed one by
    one, a crash after the version left it with no change, and the next crawl saw
    the same hash and never wrote one. event, the change as the webhook gets it, is
    given its new_version_id and queued along with it.

    prev_vid is the version the caller compared against (None: the page had none).
    Returns None and stores nothing if another crawl added a version since, which
    would store the change twice and fork the page's signed chain."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute('BEGIN IMMEDIATE')
        if cur.execute('SELECT MAX(id) FROM PageVersions WHERE page_id=?', (page_id,)).fetchone()[0] != prev_vid:
            conn.rollback()
            return None
        vid = _insert_version(cur, site_id, page_id, archived_at, content_text, content_hash, image_urls, signature, content_hash_chain, envelope=envelope)
        cur.execute('UPDATE PageVersions SET read_as=?, read_from=? WHERE id=?', (read_as, read_from, vid))
        # The saved ETag belongs to the text before this one. After a crash here it
        # would call a page that went back to that text unchanged.
        cur.execute('UPDATE Pages SET etag=NULL, last_modified=NULL WHERE id=?', (page_id,))
        if change:
            old_vid, added, removed, new_images = change
            _insert_change(cur, old_vid, vid, added, removed, new_images)
        if event:
            event['new_version_id'] = vid
            _queue_webhook(cur, event)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return vid


def fts_terms(query_text):
    """Each whitespace-separated word as a quoted FTS5 string, so punctuation is
    searched as text, not parsed as query syntax. Words are ANDed."""
    return ' '.join('"%s"' % w.replace('"', '""') for w in query_text.split())


# Scripts written without spaces between words. FTS5 stores a whole sentence as one
# word there, so a word inside it was never found.
UNSPACED = re.compile('[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]')


def _like_query(query_text):
    """(condition, values, first word) to search with LIKE. A query in an unspaced
    script keeps its AND, OR, NOT and "quoted words"; any other is one text."""
    groups, negate = [[]], False
    if UNSPACED.search(query_text):
        for word in re.findall(r'"[^"]*"|[^\s"()]+', query_text):
            if word == 'OR':
                groups.append([])
            elif word == 'NOT':
                negate = True
            elif word != 'AND' and word.strip('"*'):
                groups[-1].append((word.strip('"*'), negate))
                negate = False
    groups = [g for g in groups if g] or [[(query_text, False)]]
    values = ['%' + w.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%' for g in groups for w, _ in g]
    condition = ' OR '.join(' AND '.join("pv.content_text %sLIKE ? ESCAPE '\\'" % ('NOT ' if no else '') for _, no in g) for g in groups)
    return '(' + condition + ')', values, groups[0][0][0]


def _excerpt(text, word):
    """The place in text where word is, marked as FTS5's snippet() does."""
    at = (text or '').lower().find(word.lower())
    if at < 0:
        return (text or '')[:200]
    start, end = max(0, at - 30), at + len(word)
    return ('...' if start else '') + text[start:at] + '<b>' + text[at:end] + '</b>' + text[end:end + 60] + ('...' if len(text) > end + 60 else '')


def _first_hit(text):
    """The place around the first hit in a text from FTS5's highlight(), marked as snippet() does.
    Unicode keeps U+FDD0 and U+FDD1 free for such marks: no page has them."""
    at = text.find('\ufdd0')
    start, end = max(0, at - 30), text.find('\ufdd1', at) + 60
    part = re.sub('\ufdd0(.*?)\ufdd1', r'<b>\1</b>', text[start:end], flags=re.DOTALL)
    return ('...' if start else '') + re.sub('[\ufdd0\ufdd1]', '', part) + ('...' if len(text) > end else '')


def _search(cur, query_text, site_id, date_prefix, fts_select, fts_tail, like_select, like_tail, tail_params=()):
    """Run one search query shape. site_id and date_prefix (e.g. '2026-09') filter
    in SQL, before any limit. Falls back from FTS5 syntax to quoted words, and to
    LIKE when FTS5 is missing or cannot tell the words apart."""
    filters, params = '', []
    if site_id is not None:
        filters += ' AND pv.site_id = ?'
        params.append(site_id)
    if date_prefix:
        filters += ' AND pv.archived_at LIKE ?'
        params.append(date_prefix + '%')
    try:
        if UNSPACED.search(query_text):
            raise LookupError
        q = (fts_select + " FROM PageVersionsFTS"
             " JOIN PageVersions pv ON pv.id = PageVersionsFTS.page_version_id LEFT JOIN Pages p ON p.id = pv.page_id"
             " WHERE PageVersionsFTS MATCH ?" + filters + fts_tail)
        try:
            return cur.execute(q, (query_text, *params, *tail_params)).fetchall()
        except sqlite3.OperationalError:
            # Not valid FTS5 syntax ("open-source", "$4", a URL, a lone quote).
            # Search the words as plain terms instead of dropping to LIKE, which
            # lost ranking and highlighting and needed the words side by side.
            return cur.execute(q, (fts_terms(query_text), *params, *tail_params)).fetchall()
    except Exception:
        pass  # FTS5 is missing, or of no use here
    # basic LIKE search, with % and _ taken literally
    condition, likes, _ = _like_query(query_text)
    q = (like_select + " FROM PageVersions pv LEFT JOIN Pages p ON p.id = pv.page_id WHERE " + condition + filters + like_tail)
    return cur.execute(q, (*likes, *params, *tail_params)).fetchall()


def search_page_versions(query_text, limit=10, site_id=None, date_prefix=None, offset=0):
    """Full-text search, best match first. Each row carries page_version_id,
    content_hash, site_id, archived_at, page_id, url and a snippet with the
    matches in <b>."""
    conn = get_conn()
    conn.create_function('excerpt', 1, lambda text: _excerpt(text, _like_query(query_text)[2]))
    conn.create_function('first_hit', 1, _first_hit)
    rows = _search(
        conn.cursor(), query_text, site_id, date_prefix,
        "SELECT PageVersionsFTS.page_version_id, pv.content_hash, pv.site_id, pv.archived_at, pv.page_id, p.url,"
        # snippet() takes a time that grows with the square of the hits in a text: over a
        # minute for ten versions of a long price list, with the web UI waiting.
        " CASE WHEN length(pv.content_text) > 10000 THEN first_hit(highlight(PageVersionsFTS, 0, char(0xFDD0), char(0xFDD1)))"
        " ELSE snippet(PageVersionsFTS, 0, '<b>', '</b>', '...', 10) END as snippet",
        " ORDER BY bm25(PageVersionsFTS), pv.id LIMIT ? OFFSET ?",
        "SELECT pv.id as page_version_id, pv.content_hash, excerpt(pv.content_text) as snippet,"
        " pv.site_id, pv.archived_at, pv.page_id, p.url",
        " ORDER BY pv.id LIMIT ? OFFSET ?",
        (limit, offset))
    conn.close()
    return rows


def search_counts(query_text, site_id=None, date_prefix=None):
    """(total, {site_id: n}, {'yyyy-mm': n}) over every match, for the result
    count and the facets; the web UI used to count only the first 200 rows."""
    conn = get_conn()
    group = " GROUP BY pv.site_id, ym"
    select = "SELECT pv.site_id, substr(pv.archived_at, 1, 7) AS ym, COUNT(*) AS n"
    rows = _search(conn.cursor(), query_text, site_id, date_prefix, select, group, select, group)
    conn.close()
    sites, months = {}, {}
    for r in rows:
        sites[r['site_id']] = sites.get(r['site_id'], 0) + r['n']
        months[r['ym'] or 'unknown'] = months.get(r['ym'] or 'unknown', 0) + r['n']
    return sum(r['n'] for r in rows), sites, months

def latest_page_version(page_id):
    # By id, not archived_at: after the clock is set back, the newest time is an
    # old version, and every crawl compared against it and stored a new copy.
    conn = get_conn()
    cur = conn.cursor()
    row = cur.execute("SELECT * FROM PageVersions WHERE page_id=? ORDER BY id DESC LIMIT 1", (page_id,)).fetchone()
    conn.close()
    return row

def insert_change(old_vid, new_vid, added_text, removed_text, new_image_urls):
    with writing() as conn:
        _insert_change(conn.cursor(), old_vid, new_vid, added_text, removed_text, new_image_urls)


def recent_changes(site_id=None, limit=20, offset=0):
    """Detected changes, newest first, each with its page's url and site_id."""
    where, params = (' WHERE pv.site_id=?', (site_id,)) if site_id is not None else ('', ())
    conn = get_conn()
    rows = conn.execute(
        "SELECT c.*, pv.site_id, pv.page_id, p.url FROM Changes c JOIN PageVersions pv ON pv.id=c.page_version_new_id"
        " LEFT JOIN Pages p ON p.id=pv.page_id" + where + " ORDER BY c.id DESC LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
    conn.close()
    return rows


# A webhook that stays down must not grow the database for ever.
MAX_QUEUED_WEBHOOKS = 1000


def _queue_webhook(conn, change):
    conn.execute('INSERT INTO WebhookQueue (body, queued_at) VALUES (?, ?)',
                 (json.dumps(change), datetime.now(timezone.utc).replace(tzinfo=None).isoformat()))
    conn.execute('DELETE FROM WebhookQueue WHERE id NOT IN (SELECT id FROM WebhookQueue ORDER BY id DESC LIMIT ?)', (MAX_QUEUED_WEBHOOKS,))


def queue_webhook(change):
    with writing() as conn:
        _queue_webhook(conn, change)


def queued_webhook_id(change):
    conn = get_conn()
    row = conn.execute('SELECT MAX(id) FROM WebhookQueue WHERE body=?', (json.dumps(change),)).fetchone()
    conn.close()
    return row[0]


def queued_webhooks(limit=MAX_QUEUED_WEBHOOKS):
    conn = get_conn()
    rows = conn.execute('SELECT * FROM WebhookQueue ORDER BY id LIMIT ?', (limit,)).fetchall()
    conn.close()
    return rows


def drop_queued_webhook(queue_id, body):
    # body too: the id may be another event's by now, when a site was removed meanwhile.
    with writing() as conn:
        conn.execute('DELETE FROM WebhookQueue WHERE id=? AND body=?', (queue_id, body))


def move_queued_webhook_last(queue_id):
    with writing() as conn:
        conn.execute('UPDATE WebhookQueue SET id=(SELECT MAX(id) + 1 FROM WebhookQueue) WHERE id=?', (queue_id,))
