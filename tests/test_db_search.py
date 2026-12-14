import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from src import db


def test_db_search_runs():
    site_id = db.add_site('https://example.org', 'example.org')
    page_id = db.upsert_page(site_id, 'https://example.org', 'example.org')
    vid = db.insert_page_version(site_id, page_id, '2026-01-02T00:00:00', 'AnthropicDbSearchMarker makes Claude', 'cafebabe', [])

    rows = db.search_page_versions('AnthropicDbSearchMarker', limit=5)
    assert isinstance(rows, list) and len(rows) == 1
    row = rows[0]
    assert row['page_version_id'] == vid
    assert row['content_hash'] == 'cafebabe'
    assert '<b>AnthropicDbSearchMarker</b>' in row['snippet']

def test_search_words_with_punctuation():
    """FTS5 rejects 'open-source', '$4' or a lone quote as syntax. The old LIKE
    fallback then needed the words side by side and treated % as a wildcard."""
    site_id = db.add_site('https://punct.example', 'https://punct.example')
    page_id = db.upsert_page(site_id, 'https://punct.example/', 'https://punct.example/')
    db.insert_page_version(site_id, page_id, '2026-01-02T00:00:00',
                           'PunctMarker open-source bread, it costs $4 today', 'p-1', [])
    other = db.upsert_page(site_id, 'https://punct.example/b', 'https://punct.example/b')
    db.insert_page_version(site_id, other, '2026-01-02T00:00:00', 'PunctOther 100% rye', 'p-2', [])
    hits = db.search_page_versions('PunctMarker open-source')
    assert len(hits) == 1 and '<b>open-source</b>' in hits[0]['snippet']
    assert len(db.search_page_versions('PunctMarker $4')) == 1
    db.search_page_versions('"PunctMarker')  # a lone quote must not raise
    assert db.search_page_versions('%') == []
