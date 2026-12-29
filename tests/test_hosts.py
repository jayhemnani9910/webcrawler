import pytest

from src import db
from src.ui import app


@pytest.mark.parametrize('host, status', [
    ('127.0.0.1:1212', 200), ('[::1]:1212', 200), ('192.168.1.5', 200), ('localhost:1212', 200), ('watcher:1212', 200),
    ('nas.local:1212', 200), ('watch.example.com', 200), ('evil.com:1212', 403), ('127.0.0.1.evil.com', 403), ('[bad', 403)])
def test_only_known_host_names_are_answered(monkeypatch, host, status):
    monkeypatch.setenv('WPS_ALLOWED_HOSTS', 'other.example, watch.example.com')
    db.init_db()
    assert app.test_client().get('/', headers={'Host': host}).status_code == status
