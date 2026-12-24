"""Reprints, copy-specific recovery, entirely offline."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from a1print import gui
from a1print.archive import sha256
from a1print.watch import WatchLedger
from test_gui import request
from test_queue import archive
from test_watch import watching, scan, prepared, simulated_printer, run


@pytest.fixture(autouse=True)
def offline_only(monkeypatch, vendor_archive):
    monkeypatch.setattr(gui, 'load', lambda *args: pytest.fail('physical config read'))
    monkeypatch.setattr('a1print.mqtt.Printer', lambda *args: pytest.fail('physical printer used'))


def captured(tmp_path, plates=(1, 2, 3)):
    queue, folder = watching(tmp_path)
    source = archive(folder / 'model.gcode.3mf', plates=plates)
    scan(queue)
    return queue, source, queue.entries[0]['data_id']


def test_selected_requests_archive_only_after_every_plate_has_finished(tmp_path, monkeypatch):
    queue, source, data_id = captured(tmp_path, (1, 2))
    automatic_id = queue.entries[0]['request_id']
    assert automatic_id != data_id
    queue.edit([])
    queue.reprint(data_id, 2, ['Metadata/plate_1.gcode'])
    first_id = queue.entries[0]['request_id']
    prepared(queue); simulated_printer(queue, monkeypatch); run(queue)
    assert source.exists() and queue.watch_ledger.get(data_id)['state'] == 'available'
    assert queue.watch_ledger.request(first_id)['state'] == 'finished'
    queue.reprint(data_id, 1, ['Metadata/plate_2.gcode'])
    prepared(queue); simulated_printer(queue, monkeypatch); run(queue)
    assert not source.exists() and queue.watch_ledger.get(data_id)['state'] == 'printed'
    assert queue.watch_ledger.request(automatic_id)['state'] == 'cancelled'
    assert all(u['state'] == 'waiting' for u in queue.watch_ledger.request(automatic_id)['units'])


@pytest.mark.parametrize('field', ['request_id', 'unit_id', 'copy_index'])
def test_history_without_explicit_execution_identity_is_rejected(tmp_path, field):
    queue, _, data_id = captured(tmp_path, (1,))
    prepared(queue)
    job, = queue.jobs
    record = {'data_id': data_id, 'request_id': job.request_id, 'unit_id': job.unit_id,
              'copy_index': job.copy_index, 'plate': job.plate, 'state': 'finished'}
    del record[field]
    with pytest.raises(ValueError, match='IDが不足'):
        WatchLedger(queue.root, {'run_id': 'incomplete', 'jobs': [record]})
    assert queue.watch_ledger.request(job.request_id)['units'][0]['state'] == 'waiting'


def test_saved_reservation_without_request_id_is_not_inferred_from_data(tmp_path):
    queue, _, _ = captured(tmp_path, (1,))
    entry = dict(queue.entries[0])
    del entry['request_id']
    (queue.root / 'reservations.json').write_text(json.dumps([entry]))
    with pytest.raises(ValueError, match='依頼IDが不足'):
        gui.Reservations(gui.Options(output=queue.root))


def test_nine_plates_three_copies_are_27_unique_units_and_26_swaps(tmp_path, monkeypatch):
    queue, source, data_id = captured(tmp_path, tuple(range(1, 10)))
    queue.edit([{**queue.snapshot()['entries'][0], 'copies': 3}])
    prepared(queue)
    assert len(queue.jobs) == 27 and len({j.unit_id for j in queue.jobs}) == 27
    assert [j.copy_index for j in queue.jobs] == [1] * 9 + [2] * 9 + [3] * 9
    assert [j.plate for j in queue.jobs] == [f'Metadata/plate_{p}.gcode' for p in range(1, 10)] * 3
    observed = []
    event = queue._event
    def observe(record):
        event(record)
        if record['event'] == 'finished':
            observed.append(source.exists())
    queue._event = observe
    printer = simulated_printer(queue, monkeypatch)
    run(queue)
    assert queue.phase == 'done'
    assert sum(kind == 'print' for kind, _ in printer.operations) == 27
    assert sum(kind == 'swap' for kind, _ in printer.operations) == 26
    assert observed == [True] * 26 + [False]
    saved = queue.watch_ledger.requests_for(data_id)[0]
    assert saved['copies'] == 3 and all(u['state'] == 'finished' for u in saved['units'])
    assert not queue.entries


def test_printed_data_can_create_new_request_with_selected_plates_and_copies(tmp_path, monkeypatch):
    queue, source, data_id = captured(tmp_path)
    prepared(queue); simulated_printer(queue, monkeypatch); run(queue)
    original = queue.watch_ledger.requests_for(data_id)[0]
    archived = queue.watch_ledger.get(data_id)['archived']
    assert not source.exists()
    body = json.dumps({'id': data_id, 'copies': 2, 'plates': ['Metadata/plate_3.gcode', 'Metadata/plate_1.gcode']}).encode()
    assert request(queue, '/api/watch/reprint', body, token='wrong')[0] == 403
    assert request(queue, '/api/watch/reprint', body)[0] == 200
    assert queue.phase == 'draft' and len(queue.entries) == 1
    repeated_id = queue.entries[0]['request_id']
    assert repeated_id != data_id and queue.entries[0]['data_id'] == data_id
    prepared(queue)
    assert [(j.copy_index, j.plate) for j in queue.jobs] == [
        (1, 'Metadata/plate_1.gcode'), (1, 'Metadata/plate_3.gcode'),
        (2, 'Metadata/plate_1.gcode'), (2, 'Metadata/plate_3.gcode')]
    assert not {u['id'] for u in original['units']} & {j.unit_id for j in queue.jobs}
    assert len({j.archive for j in queue.jobs}) == 1
    printer = simulated_printer(queue, monkeypatch); run(queue)
    assert len(printer.operations) == 7
    assert queue.watch_ledger.requests_for(data_id)[0] == original
    assert queue.watch_ledger.request(repeated_id)['state'] == 'finished'
    assert queue.watch_ledger.get(data_id)['archived'] == archived
    assert len(queue.watch_ledger.records()) == 1 and len(queue.watch_ledger.requests_for(data_id)) == 2


def test_cancel_one_request_does_not_cancel_another_for_same_data(tmp_path):
    queue, _, data_id = captured(tmp_path)
    first = queue.entries[0]['request_id']
    queue.reprint(data_id, 2)
    second = queue.entries[1]['request_id']
    queue.edit([queue.snapshot()['entries'][1]])
    assert queue.watch_ledger.request(first)['state'] == 'cancelled'
    assert queue.watch_ledger.request(second)['state'] == 'queued'
    prepared(queue)
    assert len(queue.jobs) == 6 and {j.request_id for j in queue.jobs} == {second}
    restored, _ = watching(tmp_path)
    scan(restored, 10)
    assert len(restored.entries) == 1 and restored.entries[0]['request_id'] == second


def test_concurrent_requests_same_data_prepare_independently_and_share_archive(tmp_path, monkeypatch):
    queue, _, data_id = captured(tmp_path, (1, 2))
    queue.reprint(data_id, 2, ['Metadata/plate_2.gcode'])
    requests = [entry['request_id'] for entry in queue.entries]
    prepared(queue)
    assert len(queue.jobs) == 4 and len({j.archive for j in queue.jobs}) == 1
    assert len({j.unit_id for j in queue.jobs}) == 4
    simulated_printer(queue, monkeypatch); run(queue)
    assert not queue.entries
    assert all(queue.watch_ledger.request(identity)['state'] == 'finished' for identity in requests)


def test_recovery_selects_remaining_copy_units_without_replaying_completed_copies(tmp_path, monkeypatch):
    queue, _, data_id = captured(tmp_path, (1, 2))
    queue.edit([{**queue.snapshot()['entries'][0], 'copies': 3}])
    prepared(queue)
    original_ids = [j.unit_id for j in queue.jobs]
    simulated_printer(queue, monkeypatch, fail_at=5)  # two prints/Swaps, ambiguous copy 2 plate 1
    run(queue)
    assert queue.phase == 'error'
    assert [u['state'] for u in queue.watch_ledger.requests_for(data_id)[0]['units']] == [
        'finished', 'finished', 'unknown', 'waiting', 'waiting', 'waiting']
    queue.requeue_remaining([])
    prepared(queue)
    assert [(j.copy_index, j.plate) for j in queue.jobs] == [
        (2, 'Metadata/plate_2.gcode'), (3, 'Metadata/plate_1.gcode'), (3, 'Metadata/plate_2.gcode')]
    assert [j.unit_id for j in queue.jobs] == original_ids[3:]
    assert queue.entries[0]['copies'] == 1 and queue.entries[0]['unit_ids'] == original_ids[3:]
    restored, _ = watching(tmp_path)
    prepared(restored)
    assert [j.unit_id for j in restored.jobs] == original_ids[3:]
    printer = simulated_printer(restored, monkeypatch); run(restored)
    assert len(printer.operations) == 5
    assert queue.watch_ledger.requests_for(data_id)[0]['units'][2]['state'] == 'unknown'
    assert all(u['state'] == 'finished' for u in queue.watch_ledger.requests_for(data_id)[0]['units'][3:])


def test_explicit_unknown_copy_recovery_does_not_turn_into_a_new_request(tmp_path, monkeypatch):
    queue, _, data_id = captured(tmp_path, (1, 2))
    queue.edit([{**queue.snapshot()['entries'][0], 'copies': 2}])
    prepared(queue)
    identities = [j.unit_id for j in queue.jobs]
    simulated_printer(queue, monkeypatch, fail_at=3)
    run(queue)
    queue.requeue_remaining([2])
    prepared(queue)
    assert [j.unit_id for j in queue.jobs] == identities[1:]
    assert len(queue.watch_ledger.requests_for(data_id)) == 1
    simulated_printer(queue, monkeypatch); run(queue)
    assert queue.watch_ledger.requests_for(data_id)[0]['state'] == 'finished'


def test_copy_edits_and_reprint_save_failure_are_atomic(tmp_path, monkeypatch):
    queue, _, data_id = captured(tmp_path)
    before = queue.snapshot()
    def fail(entries):
        raise OSError('disk full')
    monkeypatch.setattr(queue, '_save', fail)
    with pytest.raises(OSError):
        queue.edit([{**before['entries'][0], 'copies': 3}])
    assert queue.snapshot() == before
    assert queue.watch_ledger.requests_for(data_id)[0]['copies'] == 1
    with pytest.raises(OSError):
        queue.reprint(data_id, 2)
    assert len(queue.watch_ledger.requests_for(data_id)) == 1 and len(queue.entries) == 1


def test_recovered_request_counts_are_readonly_and_finished_units_cannot_be_reused(tmp_path, monkeypatch):
    queue, _, data_id = captured(tmp_path)
    prepared(queue); simulated_printer(queue, monkeypatch, fail_at=3); run(queue)
    before_history = (queue.root / 'recovery.json').read_bytes()
    prepared(queue)
    with pytest.raises(ValueError, match='印刷済み'):
        queue.start(True)
    assert (queue.root / 'recovery.json').read_bytes() == before_history
    queue.requeue_remaining([])
    with pytest.raises(ValueError, match='回数'):
        queue.edit([{**queue.snapshot()['entries'][0], 'copies': 2}])


@pytest.mark.parametrize('copies,plates', [(0, None), (101, None), (True, None), (1.5, None),
                                          (1, []), (1, ['bad']), (1, ['Metadata/plate_1.gcode'] * 2)])
def test_invalid_reprint_selection_does_not_create_request(tmp_path, copies, plates):
    queue, _, data_id = captured(tmp_path)
    with pytest.raises(ValueError):
        queue.reprint(data_id, copies, plates)
    assert len(queue.watch_ledger.requests_for(data_id)) == 1 and len(queue.entries) == 1


def test_reprint_hash_guard_and_archived_data_fallback(tmp_path, monkeypatch):
    queue, _, data_id = captured(tmp_path)
    prepared(queue); simulated_printer(queue, monkeypatch); run(queue)
    record = queue.watch_ledger.get(data_id)
    snapshot = queue.root / record['snapshot']
    snapshot.unlink()
    queue.reprint(data_id, 1)
    assert sha256(snapshot) == record['sha256']
    queue.edit([])
    snapshot.write_bytes(b'changed')
    with pytest.raises(ValueError, match='変更'):
        queue.reprint(data_id, 1)


def test_unit_identity_cannot_be_swapped_between_copies_or_requests(tmp_path):
    queue, _, data_id = captured(tmp_path, (1,))
    queue.edit([{**queue.snapshot()['entries'][0], 'copies': 2}])
    prepared(queue)
    first, second = queue.jobs
    with pytest.raises(ValueError):
        queue.watch_ledger.reserve([replace(first, unit_id=second.unit_id)], 'wrong')
    with pytest.raises(ValueError):
        queue.watch_ledger.reserve([first, first], 'duplicate')
    with pytest.raises(ValueError):
        queue.watch_ledger.reserve([replace(first, sha256='0' * 64)], 'wrong-data')
    queue.watch_ledger.reserve(queue.jobs, 'proper')
    with pytest.raises(ValueError):
        queue.watch_ledger.outcome(second.unit_id, 'finished', 'proper')
    assert all(u['state'] == 'waiting' for u in queue.watch_ledger.requests_for(data_id)[0]['units'])
