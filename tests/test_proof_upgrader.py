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


def test_missing_local_copy_is_fetched_by_its_server_path(monkeypatch, tmp_path):
    """The restore asked the server for the local path, which it never knows."""
    server_path = '/data/ots/def.ots'
    site_id = db.add_site('https://proof2.example', 'https://proof2.example')
    page_id = db.upsert_page(site_id, 'https://proof2.example/', 'https://proof2.example/')
    vid = db.insert_page_version(site_id, page_id, '2026-01-01T00:00:00', 'x', 'def', [],
                                 witness_tx_id=server_path, proof_path=str(tmp_path / 'gone.ots'))
    asked = []

    def fake_post(url, json, timeout):
        asked.append((url.rsplit('/', 1)[1], json['ots_path']))
        if url.endswith('/fetch') and json['ots_path'] == server_path:
            return _Resp({'content_b64': 'cHJvb2Y='})
        return _Resp({'status': 'ok', 'verified': False})

    monkeypatch.setenv('OTSD_URL', 'http://otsd.test')
    monkeypatch.setattr(anchor_ots, '_has_ots_cli', lambda: False)
    monkeypatch.setattr(anchor_ots.requests, 'post', fake_post)

    proof_upgrader.run_once(anchor_dir=tmp_path / 'anchors')

    conn = db.get_conn()
    path = conn.execute('SELECT proof_path FROM PageVersions WHERE id=?', (vid,)).fetchone()[0]
    conn.close()
    assert ('fetch', server_path) in asked
    assert path == str(tmp_path / 'anchors' / 'gone.ots')
    assert (tmp_path / 'anchors' / 'gone.ots').read_bytes() == b'proof'
