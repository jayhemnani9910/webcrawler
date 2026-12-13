from pathlib import Path

from src import anchor, anchor_ots


def test_local_anchor_writes_one_file(monkeypatch, tmp_path):
    """Without ots or OTSD_URL, stamp_hash still wrote <hash>.txt, and
    anchor_hash then wrote its own fallback file next to it."""
    monkeypatch.setattr(anchor_ots, '_has_ots_cli', lambda: False)
    monkeypatch.delenv('OTSD_URL', raising=False)
    monkeypatch.setattr(anchor, 'ANCHOR_DIR', tmp_path)
    witness, proof_path = anchor.anchor_hash('ab' * 32)
    assert witness is None
    assert [p.name for p in tmp_path.iterdir()] == [Path(proof_path).name]
