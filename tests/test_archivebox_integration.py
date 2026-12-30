import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from src import archivebox_interface as abi


def test_archive_url_returns_at_once_without_archivebox(monkeypatch):
    """No archivebox on PATH used to cost three retries and 6 seconds of sleep
    per page before the crawler fell back to a direct fetch."""
    monkeypatch.setattr(abi.shutil, 'which', lambda name: None)
    slept = []
    monkeypatch.setattr(abi.time, 'sleep', lambda s: slept.append(s))
    assert abi.archive_url('https://example.com/') == {}
    assert slept == []
