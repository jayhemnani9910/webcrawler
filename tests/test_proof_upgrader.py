from src import anchor_ots, db
from src.workers import proof_upgrader


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def test_remote_proof_is_verified_by_its_server_path(monkeypatch, tmp_path):
    """With OTSD_URL and no ots CLI, the server only knows its own path for a
    proof (stored in witness_tx_id). Sending it the local copy's path got a 400
    every time, so the row stayed unverified forever."""
    server_path = '/data/ots/abc.ots'
    local_copy = tmp_path / 'ots.remote.abc.1.ots'
    local_copy.write_bytes(b'proof')
    site_id = db.add_site('https://proof.example', 'https://proof.example')
    page_id = db.upsert_page(site_id, 'https://proof.example/', 'https://proof.example/')
    vid = db.insert_page_version(site_id, page_id, '2026-01-01T00:00:00', 'x', 'abc', [],
                                 witness_tx_id=server_path, proof_path=str(local_copy))

    def fake_post(url, json, timeout):
        if json.get('ots_path') != server_path:
            r = _Resp({'error': 'path outside data dir'})
            r.status_code = 400
            return r
        return _Resp({'status': 'ok', 'verified': True})

    monkeypatch.setenv('OTSD_URL', 'http://otsd.test')
    monkeypatch.setattr(anchor_ots, '_has_ots_cli', lambda: False)
    monkeypatch.setattr(anchor_ots.requests, 'post', fake_post)

    proof_upgrader.run_once(anchor_dir=tmp_path)

    conn = db.get_conn()
    verified = conn.execute('SELECT proof_verified FROM PageVersions WHERE id=?', (vid,)).fetchone()[0]
    conn.close()
    assert verified == 1
