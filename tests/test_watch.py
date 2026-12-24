"""Folder ingestion, deduplication and Swap sequencing without physical hardware."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shutil

import pytest

from a1print import gui
from a1print.watch import WatchLedger
from test_queue import archive, FakePrinter


@pytest.fixture(autouse=True)
def offline_only(monkeypatch, vendor_archive):
    monkeypatch.setattr(gui, 'load', lambda *args: pytest.fail('physical config read'))
    monkeypatch.setattr('a1print.mqtt.Printer', lambda *args: pytest.fail('physical printer used'))


def watching(tmp_path, *, settle=3):
    folder = tmp_path / 'queue_folder'
    folder.mkdir(exist_ok=True)
    queue = gui.Reservations(gui.Options(output=tmp_path / 'gui', watch_dirs=(folder,), between_seconds=0))
    queue.watcher.settle_seconds = settle
    return queue, folder


def scan(queue, start=0):
    queue.watcher.scan(now=start)
    queue.watcher.scan(now=start + 3)


def prepared(queue):
    queue.prepare()
    queue.worker.join(5)
    assert not queue.worker.is_alive() and queue.phase == 'ready', queue.message


def simulated_printer(queue, monkeypatch, *, fail_at=None):
    class Simulated(FakePrinter):
        def __init__(self):
            super().__init__(fail_at=fail_at)
            self.operations = []
        def start(self, remote, plate):
            self.operations.append(('print', plate))
            super().start(remote, plate)
        def start_swap(self, remote, plate):
            self.operations.append(('swap', plate))
            FakePrinter.start(self, remote, plate)
    printer = Simulated()
    printer.connect = lambda: None
    printer.disconnect = lambda: None
    monkeypatch.setattr(gui, 'load', lambda *args: object())
    monkeypatch.setattr('a1print.mqtt.Printer', lambda *args: printer)
    return printer


def run(queue):
    queue.start(True)
    queue.worker.join(5)
    assert not queue.worker.is_alive()


def test_stability_snapshot_order_and_rename_deduplication(tmp_path):
    queue, folder = watching(tmp_path)
    first = archive(folder / '02.gcode.3mf', plates=(1, 2))
    second = archive(folder / '01.gcode.3mf', plates=(3,))
    queue.watcher.scan(now=0)
    assert not queue.entries
    queue.watcher.scan(now=2)
    assert not queue.entries
    queue.watcher.scan(now=3)
    assert [Path(e['source']).name for e in queue.entries] == [second.name, first.name]
    assert first.exists() and second.exists()
    prepared(queue)
    assert [j.plate for j in queue.jobs] == ['Metadata/plate_3.gcode', 'Metadata/plate_1.gcode', 'Metadata/plate_2.gcode']
    first.rename(folder / 'renamed.gcode.3mf')
    scan(queue, 10)
    assert len(queue.entries) == 2
    restored, _ = watching(tmp_path)
    scan(restored, 20)
    assert len(restored.entries) == 2 and restored.worker is None


def test_incomplete_export_and_cad_are_never_queued(tmp_path):
    queue, folder = watching(tmp_path)
    source = folder / 'partial.gcode.3mf'
    source.write_bytes(b'incomplete')
    (folder / 'model.stl').write_text('solid test\nendsolid test')
    scan(queue)
    assert not queue.entries and queue.watcher.error
    archive(source)
    scan(queue, 5)
    assert len(queue.entries) == 1 and queue.watcher.error is None


def test_changes_restart_stability_window_and_managed_folders_are_excluded(tmp_path):
    queue, folder = watching(tmp_path)
    source = archive(folder / 'part.gcode.3mf')
    queue.watcher.scan(now=0)
    archive(source, plates=(1, 2))
    queue.watcher.scan(now=3)
    assert not queue.entries
    queue.watcher.scan(now=6)
    assert len(queue.entries) == 1
    printed = folder / 'printed'; printed.mkdir()
    archive(printed / 'old.gcode.3mf', plates=(3,))
    outside = archive(tmp_path / 'outside.3mf', plates=(4,))
    (folder / 'link.3mf').symlink_to(outside)
    scan(queue, 10)
    assert len(queue.entries) == 1


def test_busy_queue_buffers_new_files_without_changing_running_jobs(tmp_path):
    queue, folder = watching(tmp_path)
    queue.phase = 'printing'
    original_jobs = queue.jobs
    archive(folder / 'next.gcode.3mf')
    scan(queue)
    assert not queue.entries and queue.jobs is original_jobs and queue.phase == 'printing'
    assert queue.watch_ledger.records()[0]['requests'][0]['state'] == 'captured'
    queue.phase = 'done'
    queue.watcher.scan(now=4)
    assert len(queue.entries) == 1 and queue.phase == 'draft'


def test_nine_plates_have_eight_swaps_and_move_only_after_all_finish(tmp_path, monkeypatch):
    queue, folder = watching(tmp_path)
    source = archive(folder / 'nine_plates.gcode.3mf', plates=tuple(range(1, 10)))
    original = source.read_bytes()
    (folder / 'model.stl').write_text('original model')
    scan(queue)
    prepared(queue)
    printer = simulated_printer(queue, monkeypatch)
    captured = []
    event = queue._event
    def observe(record):
        event(record)
        if record['event'] == 'finished':
            captured.append((record['index'], source.exists()))
    queue._event = observe
    run(queue)
    assert queue.phase == 'done'
    assert printer.operations == [operation for index in range(1, 10)
                                  for operation in ([('print', f'Metadata/plate_{index}.gcode'),
                                                     ('swap', 'Metadata/plate_1.gcode')] if index < 9 else
                                                    [('print', f'Metadata/plate_{index}.gcode')])]
    assert captured == [(i, i < 9) for i in range(1, 10)]
    upload, = queue.watch_ledger.records()
    assert upload['state'] == 'printed' and all(u['state'] == 'finished' for u in upload['requests'][0]['units'])
    assert Path(upload['archived']).read_bytes() == original and not source.exists()
    assert (folder / 'model.stl').read_text() == 'original model'
    assert not queue.entries
    shutil.copyfile(upload['archived'], source)
    scan(queue, 10)
    assert not queue.entries  # Copying a printed archive back cannot auto-print it.


def test_partial_failure_never_moves_or_automatically_replays_and_recovers_per_plate(tmp_path, monkeypatch):
    queue, folder = watching(tmp_path)
    source = archive(folder / 'multi.gcode.3mf', plates=(1, 2, 3))
    scan(queue)
    prepared(queue)
    simulated_printer(queue, monkeypatch, fail_at=3)  # print 1, Swap, then ambiguous print 2
    run(queue)
    upload, = queue.watch_ledger.records()
    assert queue.phase == 'error' and source.exists() and upload['archived'] is None
    assert [u['state'] for u in upload['requests'][0]['units']] == ['finished', 'unknown', 'waiting']
    restored, _ = watching(tmp_path)
    scan(restored, 10)
    assert len(restored.entries) == 1 and restored.worker is None
    prepared(restored)
    with pytest.raises(ValueError, match='印刷済み'):
        restored.start(True)
    assert restored.phase == 'ready'
    restored.requeue_remaining([])
    prepared(restored)
    assert [j.plate for j in restored.jobs] == ['Metadata/plate_3.gcode']
    assert restored.jobs[0].data_id == upload['id']
    assert [u['state'] for u in restored.watch_ledger.requests_for(upload['id'])[0]['units']] == ['finished', 'unknown', 'waiting']


def test_explicit_recovery_can_retry_uncertain_plate_but_not_a_finished_plate(tmp_path, monkeypatch):
    queue, folder = watching(tmp_path)
    source = archive(folder / 'multi.gcode.3mf', plates=(1, 2, 3))
    scan(queue); prepared(queue)
    simulated_printer(queue, monkeypatch, fail_at=3)
    run(queue)
    queue.requeue_remaining([2])
    prepared(queue)
    assert [j.plate for j in queue.jobs] == ['Metadata/plate_2.gcode', 'Metadata/plate_3.gcode']
    printer = simulated_printer(queue, monkeypatch)
    run(queue)
    assert queue.phase == 'done' and not source.exists()
    assert len(printer.operations) == 3  # two remaining prints and one Swap


def test_removed_reservation_and_copy_count_do_not_create_automatic_duplicates(tmp_path):
    queue, folder = watching(tmp_path)
    archive(folder / 'part.gcode.3mf')
    scan(queue)
    queue.edit([{**queue.snapshot()['entries'][0], 'copies': 2}])
    assert queue.watch_ledger.records()[0]['requests'][0]['copies'] == 2
    queue.edit([])
    assert queue.watch_ledger.records()[0]['requests'][0]['state'] == 'cancelled'
    restored, _ = watching(tmp_path)
    scan(restored, 10)
    assert not restored.entries


def test_reserved_waiting_plate_cannot_be_claimed_by_another_run(tmp_path):
    queue, folder = watching(tmp_path)
    archive(folder / 'part.gcode.3mf')
    scan(queue); prepared(queue)
    queue.watch_ledger.reserve(queue.jobs, 'one')
    with pytest.raises(ValueError):
        queue.watch_ledger.reserve(queue.jobs, 'two')
    queue.watch_ledger.end_attempt('one')
    queue.watch_ledger.reserve(queue.jobs, 'two')


def test_crash_after_start_is_unknown_and_after_confirmed_finish_is_reconciled(tmp_path):
    queue, folder = watching(tmp_path)
    archive(folder / 'part.gcode.3mf')
    scan(queue); prepared(queue)
    job, = queue.jobs
    queue.watch_ledger.reserve(queue.jobs, 'attempt')
    queue.watch_ledger.outcome(job.unit_id, 'running', 'attempt')
    restarted = WatchLedger(queue.root)
    assert restarted.request(job.request_id)['units'][0]['state'] == 'unknown'
    reconciled = WatchLedger(queue.root, {'run_id': 'attempt', 'jobs': [
        {'data_id': job.data_id, 'request_id': job.request_id, 'unit_id': job.unit_id,
         'copy_index': job.copy_index, 'plate': job.plate, 'state': 'finished'}]})
    assert reconciled.get(job.data_id)['state'] == 'printed'


def test_original_reexport_is_not_moved_or_overwritten_after_old_job_finishes(tmp_path):
    queue, folder = watching(tmp_path)
    source = archive(folder / 'part.gcode.3mf')
    scan(queue); prepared(queue)
    job, = queue.jobs
    archive(source, plates=(1, 2))
    new_data = source.read_bytes()
    queue.watch_ledger.reserve(queue.jobs, 'attempt')
    queue.watch_ledger.outcome(job.unit_id, 'running', 'attempt')
    queue.watch_ledger.outcome(job.unit_id, 'finished', 'attempt')
    assert source.read_bytes() == new_data
    old = queue.watch_ledger.get(job.data_id)
    assert old['state'] == 'printed' and old['archived'] is None and old['error']


def test_success_is_not_replayed_even_if_printed_move_fails(tmp_path, monkeypatch):
    queue, folder = watching(tmp_path)
    source = archive(folder / 'part.gcode.3mf')
    scan(queue); prepared(queue)
    job, = queue.jobs
    queue.watch_ledger.reserve(queue.jobs, 'attempt')
    queue.watch_ledger.outcome(job.unit_id, 'running', 'attempt')
    rename = Path.rename
    def fail(path, target):
        if path == source:
            raise PermissionError('move blocked')
        return rename(path, target)
    monkeypatch.setattr(Path, 'rename', fail)
    queue.watch_ledger.outcome(job.unit_id, 'finished', 'attempt')
    assert queue.watch_ledger.get(job.data_id)['state'] == 'printed' and source.exists()
    with pytest.raises(ValueError):
        queue.watch_ledger.reserve(queue.jobs, 'again')


def test_reservation_save_failure_keeps_captured_upload_recoverable(tmp_path, monkeypatch):
    queue, folder = watching(tmp_path)
    archive(folder / 'part.gcode.3mf')
    queue.watcher.scan(now=0)
    def fail(entries):
        raise OSError('disk full')
    monkeypatch.setattr(queue, '_save', fail)
    with pytest.raises(OSError):
        queue.watcher.scan(now=3)
    assert not queue.entries
    assert queue.watch_ledger.records()[0]['requests'][0]['state'] == 'captured'
    restored, _ = watching(tmp_path)
    scan(restored, 10)
    assert len(restored.entries) == 1


def test_missing_ledger_blocks_restart_instead_of_reimporting_old_exports(tmp_path):
    queue, folder = watching(tmp_path)
    archive(folder / 'part.gcode.3mf')
    scan(queue)
    queue.watch_ledger.path.unlink()
    with pytest.raises(ValueError, match='失われ'):
        watching(tmp_path)
    with pytest.raises(ValueError, match='失われ'):
        gui.Reservations(gui.Options(output=queue.root))
