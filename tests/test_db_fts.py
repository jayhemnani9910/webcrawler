"""A stale full-text row must not stop a version from being saved."""
import logging

from src import crawler, db


def test_stale_fts_row_does_not_block_a_version():
    db.init_db()
    site_id = db.add_site('https://fts-stale.example', 'https://fts-stale.example')
    page_id = db.upsert_page(site_id, 'https://fts-stale.example/', 'https://fts-stale.example/')
    conn = db.get_conn()
    next_id = (conn.execute('SELECT MAX(id) FROM PageVersions').fetchone()[0] or 0) + 1
    try:
        conn.execute('INSERT INTO PageVersionsFTS (rowid, content_text) VALUES (?, ?)', (next_id, 'left over'))
    except Exception:
        conn.close()
        return  # no FTS5 in this sqlite build, nothing to test
    conn.commit()
    conn.close()
    vid = db.insert_page_version(site_id, page_id, '2026-01-01T00:00:00', 'fresh text', 'h1', [])
    assert vid == next_id


def test_webhook_log_hides_the_url_token(monkeypatch, caplog):
    monkeypatch.setenv('WPS_WEBHOOK_URL', 'https://hooks.example/services/SECRET123')

    def boom(*a, **k):
        raise OSError('refused https://hooks.example/services/SECRET123')

    monkeypatch.setattr(crawler.requests, 'post', boom)
    with caplog.at_level(logging.WARNING):
        crawler.notify_change({'page_url': 'https://a.example/'})
    assert 'hooks.example' in caplog.text and 'SECRET123' not in caplog.text
