import time
import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from src import archivebox_interface as abi


def test_archive_and_wait_success(monkeypatch):
    calls = {'count': 0}

    def fake_archive_url(url, archivebox_args=None):
        # simulate a successful trigger
        calls['triggered'] = True
        return {'raw_output': 'ok'}

    def fake_find():
        # first two calls return empty, third returns entry
        calls['count'] += 1
        if calls['count'] < 3:
            return {}
        return {'url': 'https://example.com/page', 'outfile': '/tmp/fake.html', 'timestamp': 123}

    monkeypatch.setattr(abi, 'archive_url', fake_archive_url)
    monkeypatch.setattr(abi, 'find_archive_entry_for_url', lambda url: fake_find())
    # speed up sleep
    monkeypatch.setattr(time, 'sleep', lambda s: None)

    entry = abi.archive_and_wait('https://example.com/page', timeout=5, poll_interval=0)
    assert entry and entry.get('url') == 'https://example.com/page'


def test_archive_and_wait_timeout(monkeypatch):
    monkeypatch.setattr(abi, 'archive_url', lambda url, archivebox_args=None: {'raw_output': 'ok'})
    monkeypatch.setattr(abi, 'find_archive_entry_for_url', lambda url: {})
    monkeypatch.setattr(time, 'sleep', lambda s: None)
    entry = abi.archive_and_wait('https://nope.example/', timeout=0.1, poll_interval=0)
    assert entry == {}


def test_archive_url_returns_at_once_without_archivebox(monkeypatch):
    """No archivebox on PATH used to cost three retries and 6 seconds of sleep
    per page before the crawler fell back to a direct fetch."""
    monkeypatch.setattr(abi.shutil, 'which', lambda name: None)
    slept = []
    monkeypatch.setattr(abi.time, 'sleep', lambda s: slept.append(s))
    assert abi.archive_url('https://example.com/') == {}
    assert slept == []


def test_newest_snapshot_of_a_url_is_used(monkeypatch):
    entries = [
        {'url': 'https://example.com/p', 'timestamp': '1700000000.1', 'outfile': '/old.html'},
        {'url': 'https://example.com/other', 'timestamp': '1800000000.0', 'outfile': '/other.html'},
        {'url': 'https://example.com/p/', 'timestamp': '1700000500.5', 'outfile': '/new.html'},
    ]
    monkeypatch.setattr(abi, 'list_archives_json', lambda: entries)
    assert abi.find_archive_entry_for_url('https://example.com/p')['outfile'] == '/new.html'
    assert abi.find_archive_entry_for_url('https://example.com/none') == {}


def test_a_url_path_is_not_a_local_file(monkeypatch, tmp_path):
    """ArchiveBox's "path" is the path of the URL: a link to /etc/passwd on a watched
    site had this machine's own file stored as the page."""
    secret = tmp_path / 'secret'
    secret.write_text('private')
    url = 'https://example.com' + str(secret)
    entry = {'url': url, 'path': str(secret), 'timestamp': '1'}
    monkeypatch.setattr(abi, 'list_archives_json', lambda: [entry])
    assert abi.get_archived_html(url) == ('', entry)
    snapshot = tmp_path / 'index.html'
    snapshot.write_text('<p>Page</p>')
    entry['out_dir'] = str(tmp_path)
    assert abi.get_archived_html(url)[0] == '<p>Page</p>'
