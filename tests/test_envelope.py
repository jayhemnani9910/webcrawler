"""Signed records: what `verify` accepts and what it catches."""
import json
import sys

import pytest

from src import crypto_asym, db, envelope, merkle, utils
from src import main as main_module


@pytest.fixture
def page(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'v.db')
    db.init_db()
    site_id = db.add_site('https://v.example', 'https://v.example')
    url = 'https://v.example/a'
    return site_id, db.upsert_page(site_id, url, url), url


def _store(page, text, when, prev=None):
    site_id, page_id, url = page
    h = utils.hash_text(text)
    record = envelope.build(url, when, h, [], prev and prev['content_hash_chain'])
    vid = db.insert_version_with_change(site_id, page_id, when, text, h, [],
                                        signature=crypto_asym.sign_bytes(record.encode('utf-8')),
                                        content_hash_chain=utils.hash_text(record), envelope=record,
                                        prev_vid=prev and prev['id'])
    assert vid
    return db.latest_page_version(page_id)


def _store_old_style(page, text, when, prev=None):
    site_id, page_id, _ = page
    h = utils.hash_text(text)
    leaves = [x.encode() for x in ([prev['content_hash']] if prev else []) + [h]]
    db.insert_page_version(site_id, page_id, when, text, h, [], signature=crypto_asym.sign_bytes(text.encode()),
                           content_hash_chain=merkle.merkle_root(leaves).hex())
    return db.latest_page_version(page_id)


def _sql(sql, *params):
    conn = db.get_conn()
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _three(page):
    v1 = _store(page, 'one', '2026-01-01T00:00:00')
    v2 = _store(page, 'two', '2026-01-02T00:00:00', v1)
    return v1, v2, _store(page, 'three', '2026-01-03T00:00:00', v2)


def test_untouched_versions_pass(page):
    v1, v2, v3 = _three(page)
    counts, failures = envelope.verify_all()
    assert failures == [] and counts == {'checked': 3, 'unsigned': 0, 'text_only': 0}
    assert json.loads(v3['envelope']) == {'v': 1, 'url': page[2], 'archived_at': '2026-01-03T00:00:00', 'images_hash': utils.hash_text('[]'),
                                          'content_hash': utils.hash_text('three'), 'prev': v2['content_hash_chain']}


@pytest.mark.parametrize('column,value', [
    ('content_text', 'edited'), ('archived_at', '2020-01-01T00:00:00'), ('content_hash', 'f' * 64),
    ('content_hash_chain', 'f' * 64), ('signature', '00' * 64), ('envelope', None), ('envelope', '{}')])
def test_an_edited_version_is_caught(page, column, value):
    _, v2, _ = _three(page)
    _sql('UPDATE PageVersions SET %s=? WHERE id=?' % column, value, v2['id'])
    assert v2['id'] in [f[0] for f in envelope.verify_all()[1]]


def test_a_removed_version_and_a_moved_page_are_caught(page):
    v1, v2, v3 = _three(page)
    _sql('DELETE FROM PageVersions WHERE id=?', v2['id'])
    assert [f[0] for f in envelope.verify_all()[1]] == [v3['id']]
    _sql('UPDATE Pages SET url=? WHERE id=?', 'https://v.example/other', page[1])
    assert [f[0] for f in envelope.verify_all()[1]] == [v1['id'], v3['id']]


def test_text_edited_with_its_hash_still_fails(page):
    """Recomputing the plain hash is not enough: the signed record names the old one."""
    _, v2, _ = _three(page)
    _sql('UPDATE PageVersions SET content_text=?, content_hash=? WHERE id=?', 'edited', utils.hash_text('edited'), v2['id'])
    assert [f[0] for f in envelope.verify_all()[1]] == [v2['id']]


def test_versions_from_before_signed_records_still_verify(page):
    old1 = _store_old_style(page, 'one', '2026-01-01T00:00:00')
    old2 = _store_old_style(page, 'two', '2026-01-02T00:00:00', old1)
    _store(page, 'three', '2026-01-03T00:00:00', old2)
    counts, failures = envelope.verify_all()
    assert failures == [] and counts == {'checked': 3, 'unsigned': 0, 'text_only': 2}
    _sql('UPDATE PageVersions SET content_text=? WHERE id=?', 'edited', old1['id'])
    assert [f[0] for f in envelope.verify_all()[1]] == [old1['id']]


def test_a_second_crawl_cannot_store_the_same_change_twice(page):
    v1 = _store(page, 'one', '2026-01-01T00:00:00')
    _store(page, 'two', '2026-01-02T00:00:00', v1)
    site_id, page_id, url = page
    late = db.insert_version_with_change(site_id, page_id, '2026-01-02T00:00:01', 'two', utils.hash_text('two'), [],
                                         change=(v1['id'], 'two', 'one', []), prev_vid=v1['id'])
    assert late is None
    assert envelope.verify_all()[0]['checked'] == 2


def test_latest_version_survives_a_clock_set_back(page):
    v1 = _store(page, 'one', '2026-06-01T00:00:00')
    v2 = _store(page, 'two', '2026-01-01T00:00:00', v1)
    assert db.latest_page_version(page[1])['id'] == v2['id']


def test_verify_command_exit_codes(page, monkeypatch, capsys):
    _, v2, _ = _three(page)
    monkeypatch.setattr(sys, 'argv', ['main', 'verify'])
    main_module.main()
    assert '3 versions checked, 0 failed' in capsys.readouterr().out
    _sql('UPDATE PageVersions SET content_text=? WHERE id=?', 'edited', v2['id'])
    with pytest.raises(SystemExit) as e:
        main_module.main()
    assert e.value.code == 1
    assert 'version %d' % v2['id'] in capsys.readouterr().out


def test_blanked_signatures_do_not_pass(page, monkeypatch, capsys):
    """Without the key, every hash can still be recomputed and the signature blanked."""
    site_id, page_id, url = page
    v1 = _store(page, 'one', '2026-01-01T00:00:00')
    h = utils.hash_text('forged')
    record = envelope.build(url, v1['archived_at'], h, [], None)
    _sql('UPDATE PageVersions SET content_text=?, content_hash=?, envelope=?, content_hash_chain=?, signature=NULL WHERE id=?',
         'forged', h, record, utils.hash_text(record), v1['id'])
    monkeypatch.setattr(sys, 'argv', ['main', 'verify'])
    with pytest.raises(SystemExit):
        main_module.main()
    assert 'not signed' in capsys.readouterr().out
    monkeypatch.setattr(sys, 'argv', ['main', 'verify', '--allow-unsigned'])
    main_module.main()
    assert '1 unsigned' in capsys.readouterr().out


def test_an_old_row_without_its_chain_hash_is_caught(page):
    """Dropping the first old version and blanking the next one's chain hash hid the gap."""
    old1 = _store_old_style(page, 'one', '2026-01-01T00:00:00')
    old2 = _store_old_style(page, 'two', '2026-01-02T00:00:00', old1)
    _sql('DELETE FROM PageVersions WHERE id=?', old1['id'])
    _sql('UPDATE PageVersions SET content_hash_chain=NULL WHERE id=?', old2['id'])
    assert [f[0] for f in envelope.verify_all()[1]] == [old2['id']]


def test_verify_can_look_at_one_site_only(page):
    v1 = _store(page, 'one', '2026-01-01T00:00:00')
    _sql('UPDATE PageVersions SET content_text=? WHERE id=?', 'edited', v1['id'])
    other = db.add_site('https://w.example', 'https://w.example')
    assert envelope.verify_all(other)[1] == [] and len(envelope.verify_all(page[0])[1]) == 1


def test_a_signed_record_passed_off_as_old_text_is_caught(page):
    v1 = _store(page, 'one', '2026-01-01T00:00:00')
    h = utils.hash_text(v1['envelope'])
    _sql('UPDATE PageVersions SET content_text=envelope, envelope=NULL, content_hash=?, content_hash_chain=? WHERE id=?',
         h, merkle.merkle_root([h.encode()]).hex(), v1['id'])
    assert len(envelope.verify_all()[1]) == 1


def test_versions_signed_before_pynacl_was_installed_pass(page, monkeypatch, tmp_path):
    monkeypatch.setattr(crypto_asym, 'KEY_DIR', tmp_path / 'k')
    monkeypatch.setattr(crypto_asym, 'SK_PATH', tmp_path / 'k' / 'sk')
    monkeypatch.setattr(crypto_asym, 'VK_PATH', tmp_path / 'k' / 'vk')
    monkeypatch.setattr(crypto_asym, '_HAS_LIBSODIUM', False)
    v1 = _store(page, 'one', '2026-01-01T00:00:00')
    monkeypatch.setattr(crypto_asym, '_HAS_LIBSODIUM', True)
    _store(page, 'two', '2026-01-02T00:00:00', v1)
    assert envelope.verify_all()[1] == []
    _sql("UPDATE PageVersions SET signature=? WHERE id=?", 'ab' * 32, v1['id'])
    assert len(envelope.verify_all()[1]) == 1


def test_verify_reads_in_batches_across_pages(page, monkeypatch):
    """Two pages taking turns, over several batches."""
    monkeypatch.setattr(envelope, 'BATCH', 3)
    site_id, first, url = page
    other = db.upsert_page(site_id, url + 'b', url + 'b')
    prev = {first: None, other: None}
    for i in range(10):
        p = (first, other)[i % 2]
        prev[p] = _store((site_id, p, url if p == first else url + 'b'), 'text %d' % i, '2026-01-01T00:00:%02d' % (i % 60), prev[p])
    assert envelope.verify_all() == ({'checked': 10, 'unsigned': 0, 'text_only': 0}, [])


def test_an_edited_image_list_is_caught(page):
    v1 = _store(page, 'one', '2026-01-01T00:00:00')
    for changed in ('["https://v.example/x.png"]', 'not json'):
        _sql('UPDATE PageVersions SET image_urls=? WHERE id=?', changed, v1['id'])
        assert len(envelope.verify_all()[1]) == 1
