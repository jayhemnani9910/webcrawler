import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from src.ui import app
from src import db
from src.merkle_sync import create_delta, attach_sequence_and_sign


def test_obsolete_delta_rejected():
    # ensure DB and site exist
    db.init_db()
    site_id = db.add_site('http://example.com', 'example.com')
    # create and store a signed delta (this will increment sequence/lamport)
    delta = create_delta(site_id, [{'payload': 'first'}])
    signed = attach_sequence_and_sign(delta)
    client = app.test_client()
    # re-post the same delta (same sequence/lamport) -> should be treated as obsolete
    resp = client.post('/api/merkle/push', json={'delta': signed['delta'], 'signature': signed['signature']})
    assert resp.status_code == 409
    j = resp.get_json()
    assert j is not None
    assert 'obsolete' in (j.get('error') or '')


def test_delta_verifies_when_kms_signing_is_configured(monkeypatch):
    """signer_did names the local Ed25519 key, so the delta must be signed with
    that key even when a KMS provider signs page versions."""
    from src import crypto_asym
    from src.merkle_sync import verify_delta

    class FakeKms:
        def sign(self, key_id, data):
            return b'\x01' * 64

        def verify(self, key_id, data, sig):
            return sig == b'\x01' * 64

    monkeypatch.setenv('WPS_KMS_KEY_ID', 'test-key')
    monkeypatch.setattr(crypto_asym, '_get_kms_provider', lambda: FakeKms())
    site_id = db.add_site('http://kms.example.com', 'kms.example.com')
    signed = attach_sequence_and_sign(create_delta(site_id, [{'payload': 'kms'}]))
    assert verify_delta(signed['delta'], signed['signature'])
