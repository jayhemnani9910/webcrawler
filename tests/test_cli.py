from src import db
from src.main import format_search_hit


def test_cli_search_prints_one_clean_line_per_hit():
    site_id = db.add_site('https://cli.example', 'https://cli.example')
    page_id = db.upsert_page(site_id, 'https://cli.example/menu', 'https://cli.example/menu')
    vid = db.insert_page_version(site_id, page_id, '2026-05-01T00:00:00',
                                 'Menu\nOur CliSearchMarker loaf\ncosts 4 dollars', 'c1', [])
    rows = db.search_page_versions('CliSearchMarker', limit=5)
    line = format_search_hit(rows[0])
    assert '\n' not in line and '<b>' not in line
    assert line.startswith('%d  2026-05-01T00:00:00  https://cli.example/menu  ' % vid)
    assert 'CliSearchMarker' in line
