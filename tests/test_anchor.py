import time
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


def test_a_hanging_ots_command_is_given_up(monkeypatch, tmp_path):
    ots = tmp_path / 'ots'
    ots.write_text('#!/bin/sh\nexec sleep 30\n')
    ots.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path), prepend=':')
    monkeypatch.delenv('OTSD_URL', raising=False)
    monkeypatch.setattr(anchor_ots, 'OTS_TIMEOUT', 0.3)
    started = time.monotonic()
    assert anchor_ots.stamp_hash('ab' * 32, tmp_path / 'a') is None
    assert not anchor_ots.upgrade_ots('x.ots') and not anchor_ots.verify_ots('x.ots')
    assert time.monotonic() - started < 10
