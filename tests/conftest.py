import atexit
import os
import shutil
import sys
import tempfile

import pytest

# Key, anchor and log paths are read when src modules are imported, and the
# defaults are relative to the working directory, so the suite used to write
# keys/ into the checkout. Point them at a throwaway dir before any import.
_RUNTIME = tempfile.mkdtemp(prefix='wps-tests-')
atexit.register(shutil.rmtree, _RUNTIME, ignore_errors=True)
os.environ['WPS_KEY_DIR'] = os.path.join(_RUNTIME, 'keys')
os.environ['WPS_KEY_PATH'] = os.path.join(_RUNTIME, 'keys', 'hmac.key')
os.environ['WPS_ANCHOR_DIR'] = os.path.join(_RUNTIME, 'anchors')
os.environ['WPS_LOG_DIR'] = os.path.join(_RUNTIME, 'logs')

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src import db  # noqa: E402  (after the env setup above)


@pytest.fixture(scope='session', autouse=True)
def test_database(tmp_path_factory):
    """Run the suite against a throwaway database.

    db.DB_PATH otherwise points at watcher.db in the repo root, which does not
    exist on a fresh checkout (it is gitignored), so any test that queries the
    schema fails. Pointing it at a temp file also keeps the suite from writing
    to a real watcher.db when one is present.
    """
    db.DB_PATH = tmp_path_factory.mktemp('watcher') / 'watcher.db'
    db.init_db()
    return db.DB_PATH


@pytest.fixture(autouse=True)
def webhook_is_up(monkeypatch):
    """crawler remembers for the rest of a cycle that the webhook is down."""
    from src import crawler
    monkeypatch.setattr(crawler, '_webhook_down', False)
