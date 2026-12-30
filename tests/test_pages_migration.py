"""Databases made before Pages were unique per site are rebuilt in place."""
import sqlite3
import threading

import pytest

from src import db

OLD_SCHEMA = """
CREATE TABLE Sites (id INTEGER PRIMARY KEY, root_url TEXT UNIQUE, normalized_root TEXT, active INTEGER DEFAULT 1,
    last_crawled TEXT, status TEXT, robots_txt TEXT, crawl_delay INTEGER DEFAULT 1);
CREATE TABLE Pages (id INTEGER PRIMARY KEY, site_id INTEGER, url TEXT, normalized_url TEXT UNIQUE, status TEXT,
    last_archived TEXT, FOREIGN KEY(site_id) REFERENCES Sites(id) ON DELETE CASCADE);
CREATE TABLE PageVersions (id INTEGER PRIMARY KEY, site_id INTEGER, page_id INTEGER, archived_at TEXT, content_text TEXT,
    content_hash TEXT, image_urls TEXT, FOREIGN KEY(site_id) REFERENCES Sites(id), FOREIGN KEY(page_id) REFERENCES Pages(id));
CREATE TABLE Changes (id INTEGER PRIMARY KEY, page_version_old_id INTEGER, page_version_new_id INTEGER, added_text TEXT,
    removed_text TEXT, new_image_urls TEXT, detected_at TEXT);
INSERT INTO Sites (id, root_url, normalized_root) VALUES (1, 'https://a.example', 'https://a.example'),
    (2, 'https://blog.a.example', 'https://blog.a.example');
INSERT INTO Pages (id, site_id, url, normalized_url, status) VALUES
    (7, 1, 'https://blog.a.example/post', 'https://blog.a.example/post', 'archived'), (9, 1, 'https://a.example/', 'https://a.example/', 'pending');
INSERT INTO PageVersions (id, site_id, page_id, archived_at, content_text, content_hash) VALUES
    (3, 1, 7, '2026-01-01T00:00:00', 'old text', 'h1'), (4, 1, 7, '2026-01-02T00:00:00', 'new text', 'h2');
INSERT INTO Changes (id, page_version_old_id, page_version_new_id, added_text) VALUES (1, 3, 4, 'new text');
"""


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    path = tmp_path / 'old.db'
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.commit()
    conn.close()
    monkeypatch.setattr(db, 'DB_PATH', path)
    return path


def _rows(sql):
    conn = db.get_conn()
    rows = [tuple(r) for r in conn.execute(sql).fetchall()]
    conn.close()
    return rows


def test_old_rows_keep_their_ids_and_two_sites_can_share_a_page(old_db):
    db.init_db()
    assert _rows('SELECT id, site_id, url, status FROM Pages ORDER BY id') == [
        (7, 1, 'https://blog.a.example/post', 'archived'), (9, 1, 'https://a.example/', 'pending')]
    assert _rows('SELECT id, page_id FROM PageVersions ORDER BY id') == [(3, 7), (4, 7)]
    assert len(_rows('SELECT id FROM Changes')) == 1
    assert _rows('PRAGMA foreign_key_check') == []
    url = 'https://blog.a.example/post'
    assert db.upsert_page(1, url, url) == 7
    second = db.upsert_page(2, url, url)
    assert second != 7 and db.upsert_page(2, url, url) == second
    db.init_db()  # a second start changes nothing
    assert len(_rows('SELECT id FROM Pages')) == 3


def test_a_failed_rebuild_leaves_the_old_table(old_db):
    conn = sqlite3.connect(old_db)
    conn.execute('CREATE TABLE Pages_new (x)')  # makes the rebuild fail
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError):
        db.init_db()
    assert len(_rows('SELECT id FROM Pages')) == 2
    assert len(_rows('SELECT id FROM PageVersions')) == 2


def test_two_processes_starting_at_once(old_db):
    errors = []

    def start():
        try:
            db.init_db()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=start) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(_rows('SELECT id FROM Pages')) == 2
    assert _rows('PRAGMA foreign_key_check') == []


def test_a_subdomain_that_held_the_homepage_key_gives_it_back(old_db):
    conn = sqlite3.connect(old_db)
    conn.execute("DELETE FROM Pages WHERE id=9")
    conn.execute("UPDATE Pages SET url='https://blog.a.example/', normalized_url='https://a.example/' WHERE id=7")
    conn.commit()
    conn.close()
    db.init_db()
    assert _rows('SELECT id, normalized_url FROM Pages') == [(7, 'https://blog.a.example/')]
    assert db.upsert_page(1, 'https://a.example', 'https://a.example/') != 7
    assert len(_rows('SELECT id FROM PageVersions')) == 2


def test_a_second_entry_for_one_site_is_turned_off(old_db):
    conn = sqlite3.connect(old_db)
    conn.execute("INSERT INTO Sites (id, root_url, normalized_root) VALUES (3, 'http://www.a.example/menu', 'http://www.a.example'),"
                 " (4, 'https://new.example', 'https://new.example'),"
                 " (5, 'http://b.example', 'b.example'), (6, 'http://c.example', 'c.example'), (7, 'http://d.example', NULL), (8, 'e.example', 'https://'),"
                 " (9, 'https://off.example', 'https://off.example'), (10, 'https://off.example/menu', 'https://off.example')")
    conn.execute("UPDATE Sites SET active=0 WHERE id=9")
    conn.execute("INSERT INTO Pages (id, site_id, url, normalized_url) VALUES (20, 3, 'http://a.example/menu', 'http://a.example/menu'),"
                 " (21, 8, 'https://', 'https:///'), (22, 9, 'https://off.example/', 'https://off.example/')")
    conn.execute("INSERT INTO PageVersions (id, site_id, page_id, content_text) VALUES (30, 3, 20, 'menu')")
    conn.commit()
    conn.close()
    db.init_db()
    assert _rows('SELECT normalized_root FROM Sites WHERE id IN (5, 7, 8)') == [('http://b.example',), ('http://d.example',), ('https://e.example',)]
    assert _rows('SELECT id, site_id FROM Pages ORDER BY id') == [(7, 1), (9, 1), (20, 1), (22, 9)]
    assert _rows('SELECT site_id FROM PageVersions WHERE id=30') == [(1,)]
    assert _rows('SELECT id, active FROM Sites ORDER BY id') == [(1, 1), (2, 1), (3, 0), (4, 1), (5, 1), (6, 1), (7, 1), (8, 1), (9, 0), (10, 1)]
    conn = db.get_conn()
    conn.execute('UPDATE Sites SET active=1')  # the owner's choice from now on
    conn.commit()
    conn.close()
    db.init_db()
    assert _rows('SELECT COUNT(*) FROM Sites WHERE active=1') == [(10,)]


def test_of_two_entries_the_one_with_history_stays_on(old_db):
    conn = sqlite3.connect(old_db)
    conn.execute("INSERT INTO Sites (id, root_url, normalized_root) VALUES (3, 'https://plain.example', 'https://plain.example'),"
                 " (4, 'http://plain.example', 'http://plain.example')")
    conn.execute("INSERT INTO Pages (id, site_id, url, normalized_url) VALUES (30, 3, 'https://plain.example', 'https://plain.example/'),"
                 " (31, 4, 'http://plain.example', 'http://plain.example/')")
    conn.execute("INSERT INTO PageVersions (id, site_id, page_id, content_text) VALUES (40, 4, 31, 'text')")
    conn.commit()
    conn.close()
    db.init_db()
    assert _rows('SELECT id, active FROM Sites WHERE id>2') == [(3, 0), (4, 1)]
