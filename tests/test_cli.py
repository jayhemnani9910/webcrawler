import sys

import pytest

from src import db
from src import main as main_module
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


def test_run_once_crawls_one_time_and_returns(monkeypatch, capsys):
    """Plain `run` never exits, so the systemd timer started it once and then
    had nothing left to do."""
    calls = []
    monkeypatch.setattr(main_module.SiteWatcher, 'run_cycle', lambda self: calls.append(1))
    monkeypatch.setattr(main_module, 'wait_until', lambda due: pytest.fail('--once must not wait for another cycle'))
    monkeypatch.setattr(sys, 'argv', ['main', 'run', '--once'])
    main_module.main()
    assert calls == [1]
    assert 'Crawl cycle completed' in capsys.readouterr().out


@pytest.mark.parametrize('args, said', [
    (['changes', '--limit', '9' * 20], 'is not between'),
    (['verify', '--site', '9' * 20], 'is not between'),
    (['remove-site', '9' * 20], 'is not between'),
    (['web', '--port', '99999'], 'is not between'),
    (['verify', '--site', 'x'], 'invalid number value'),
    (['verify', '--site', '999999'], 'no site with id'),
    (['add-site', 'https://agent.example', '--agent', '日本'], 'plain characters'),
])
def test_impossible_arguments_are_refused(monkeypatch, capsys, args, said):
    monkeypatch.setattr(sys, 'argv', ['main', *args])
    with pytest.raises(SystemExit) as e:
        main_module.main()
    assert e.value.code not in (0, None)
    assert said in capsys.readouterr().err + str(e.value.code)
