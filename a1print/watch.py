"""Offline folder ingestion with independent print requests and physical outcomes."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
import uuid

from a1swap.verify import verify_file

from .archive import check_archive, sha256
from .recovery import save_json
from .requests import RequestLedger

EXCLUDED = {'printed', '.watch-conflicts'}


class WatchLedger(RequestLedger):
    """Keep deduplication and physical outcomes independent of GUI restarts."""

    def __init__(self, root: Path, history: dict | None = None):
        self.root = root.resolve()
        self.path = self.root / 'queue.sqlite3'
        self.archive_lock = threading.Lock()
        marker = self.root / 'queue-ledger.json'
        if marker.exists() and not self.path.is_file():
            raise ValueError('監視台帳が失われています。バックアップを復元してください。')
        with closing(self.connect()) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS print_data (
                    id TEXT PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE,
                    origin TEXT NOT NULL, watch_root TEXT NOT NULL,
                    snapshot TEXT NOT NULL, state TEXT NOT NULL,
                    archived TEXT, error TEXT, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS data_plates (
                    data_id TEXT NOT NULL REFERENCES print_data(id), plate TEXT NOT NULL,
                    PRIMARY KEY(data_id, plate)
                );
            ''')
            saved_id = db.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()
            if marker.exists():
                identity = json.loads(marker.read_text(encoding='utf-8')).get('identity')
                if saved_id is None or saved_id['value'] != identity:
                    raise ValueError('監視台帳の識別情報が一致しません。バックアップを復元してください。')
            else:
                if saved_id is None:
                    db.execute("INSERT INTO metadata(key,value) VALUES ('identity',?)", (uuid.uuid4().hex,))
                    db.commit()
                identity = db.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()['value']
                save_json(marker, {'identity': identity})
            self.initialize_requests(db)
            # Reconcile known completion before classifying interrupted units.
            for job in (history or {}).get('jobs', []):
                if not job.get('data_id'):
                    continue
                if (not job.get('request_id') or not job.get('unit_id')
                        or type(job.get('copy_index')) is not int or job['copy_index'] < 1):
                    raise ValueError('実行履歴の印刷依頼・実行IDが不足しています。')
                request_id = job['request_id']
                copy_index = job['copy_index']
                unit_id = job['unit_id']
                unit = db.execute('SELECT u.*,r.data_id FROM request_units u JOIN requests r ON r.id=u.request_id WHERE u.id=?', (unit_id,)).fetchone()
                if (unit is None or unit['data_id'] != job['data_id'] or unit['request_id'] != request_id
                        or unit['plate'] != job['plate'] or unit['copy_index'] != copy_index):
                    raise ValueError('実行履歴に対応する印刷依頼がありません。復元してください。')
                if job['state'] == 'finished':
                    db.execute("UPDATE request_units SET state='finished' WHERE id=? AND attempt=?", (unit_id, history['run_id']))
            db.execute("UPDATE request_units SET state='unknown' WHERE state='running'")
            for request in db.execute('SELECT id FROM requests').fetchall():
                self._sync_request(db, request['id'])
            self._sync_data(db)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def find(self, digest: str) -> dict | None:
        with closing(self.connect()) as db:
            row = db.execute('SELECT * FROM print_data WHERE sha256=?', (digest,)).fetchone()
            return dict(row) if row else None

    def get(self, identity: str) -> dict:
        with closing(self.connect()) as db:
            row = db.execute('SELECT * FROM print_data WHERE id=?', (identity,)).fetchone()
            if row is None:
                raise ValueError('print data not found')
            result = dict(row)
            result['plates'] = [dict(p) for p in db.execute(
                'SELECT plate FROM data_plates WHERE data_id=? ORDER BY rowid', (identity,))]
            result['requests'] = self.requests_for(identity)
            return result

    def records(self) -> list[dict]:
        with closing(self.connect()) as db:
            ids = [row['id'] for row in db.execute('SELECT id FROM print_data ORDER BY created,rowid')]
        return [self.get(identity) for identity in ids]

    def register(self, identity: str, digest: str, origin: Path, folder: Path,
                 snapshot: Path, plates: list[str]) -> dict:
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO print_data(id,sha256,origin,watch_root,snapshot,state) '
                       "VALUES (?,?,?,?,?,'available')", (identity, digest, str(origin), str(folder),
                                                        str(snapshot.relative_to(self.root))))
            if db.execute('SELECT changes()').fetchone()[0]:
                db.executemany('INSERT INTO data_plates(data_id,plate) VALUES (?,?)',
                               [(identity, plate) for plate in plates])
                self._insert_request(db, identity, 1, plates, state='captured')
        return self.find(digest)

    def archive_printed(self, identity: str) -> None:
        with self.archive_lock:
            self._archive_printed(identity)

    def _archive_printed(self, identity: str) -> None:
        record = self.get(identity)
        if record['state'] != 'printed' or record['archived']:
            return
        source, folder = Path(record['origin']), Path(record['watch_root'])
        destination = folder / 'printed' / identity / source.relative_to(folder)
        staging = destination.with_name(destination.name + '.moving')
        error = None
        try:
            if destination.is_file() and sha256(destination) == record['sha256']:
                pass  # Recover a crash between rename and database commit.
            elif staging.is_file() and sha256(staging) == record['sha256'] and not destination.exists():
                staging.rename(destination)
            elif not source.exists():
                raise ValueError('印刷は完了していますが元の出力ファイルが見つかりません。')
            elif source.is_symlink() or sha256(source) != record['sha256']:
                raise ValueError('印刷は完了しています。元ファイルが更新されたため移動しません。')
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists() or staging.exists():
                    raise ValueError('printedの同名ファイルを上書きしません。保存先を確認してください。')
                source.rename(staging)
                if sha256(staging) != record['sha256']:
                    # The producer changed/replaced the file during the move.
                    try:
                        os.link(staging, source)  # Never overwrite a new export.
                        staging.unlink()
                    except FileExistsError:
                        conflict = folder / '.watch-conflicts' / identity / source.name
                        conflict.parent.mkdir(parents=True, exist_ok=True)
                        staging.rename(conflict)
                    raise ValueError('移動中に元ファイルが更新されました。出力フォルダを確認してください。')
                staging.rename(destination)
        except (OSError, ValueError):
            error = '印刷済みの記録は保存済みですがprintedへ移動できません。出力フォルダを確認してください。'
        with closing(self.connect()) as db, db:
            db.execute('UPDATE print_data SET archived=?,error=? WHERE id=?',
                       (str(destination) if error is None else None, error, identity))


class FolderWatcher:
    """Snapshot stable sliced exports in filename order; leave models untouched."""

    def __init__(self, reservations, folders: tuple[Path, ...], *, settle_seconds: float = 3):
        self.reservations = reservations
        self.ledger = reservations.watch_ledger
        self.folders = tuple(sorted({p.resolve() for p in folders}))
        for folder in self.folders:
            if (not folder.is_dir() or folder.name in EXCLUDED or folder == reservations.root
                    or reservations.root.is_relative_to(folder)):
                raise ValueError('watch an existing export folder outside GUI managed storage')
        self.settle_seconds = settle_seconds
        self.observed = {}
        self.handled = {}
        self.error = None
        self.stop = threading.Event()
        self.thread = None

    @staticmethod
    def signature(source: Path) -> tuple:
        stat = source.stat()
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    def scan(self, *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        present = set()
        for folder in self.folders:
            for source in sorted(folder.rglob('*'), key=lambda p: p.relative_to(folder).as_posix()):
                if (not source.name.lower().endswith('.3mf') or not source.is_file() or source.is_symlink()
                        or any(p in EXCLUDED for p in source.relative_to(folder).parts)
                        or not source.resolve().is_relative_to(folder)):
                    continue
                present.add(source)
                signature = self.signature(source)
                previous = self.observed.get(source)
                if previous is None or previous[0] != signature:
                    self.observed[source] = (signature, now)
                    continue
                if now - previous[1] < self.settle_seconds or self.handled.get(source) == signature:
                    continue
                try:
                    self.capture(source, folder, signature)
                except (ValueError, OSError) as exc:
                    self.error = str(exc)
                    if isinstance(exc, ValueError) and self.signature(source) == signature:
                        self.handled[source] = signature
                    # A changed signature retries incomplete exports; never admit them.
                    continue
                self.handled[source] = signature
                self.error = None
        self.observed = {p: value for p, value in self.observed.items() if p in present}
        self.handled = {p: value for p, value in self.handled.items() if p in present}
        for identity in self.ledger.pending_requests():
            self.reservations.add_watch_request(identity)
        for record in self.ledger.records():
            if record['state'] == 'printed' and not record['archived']:
                self.ledger.archive_printed(record['id'])

    def capture(self, source: Path, folder: Path, signature: tuple) -> None:
        identity = uuid.uuid4().hex
        storage = self.reservations.root / 'inputs' / identity
        storage.mkdir(parents=True)
        snapshot = storage / source.name
        try:
            shutil.copyfile(source, snapshot)
            if self.signature(source) != signature:
                raise ValueError('export is still being written')
            digest = sha256(snapshot)
            if self.ledger.find(digest):
                return
            check_archive(snapshot)
            result = verify_file(snapshot, require_swap=False)
            if not result.ok:
                raise ValueError(source.name + ': ' + (result.input_error or '; '.join(
                    reason for plate in result.plates for reason in plate.reasons)))
            if self.signature(source) != signature:
                raise ValueError('export changed during validation')
            plates = [p.source.rsplit('!', 1)[1] for p in result.plates]
            record = self.ledger.register(identity, digest, source, folder, snapshot, plates)
            if record['id'] != identity:
                return
            storage = None  # Ledger now owns this immutable snapshot.
        finally:
            if storage is not None:
                shutil.rmtree(storage)

    def start(self) -> None:
        def run():
            while not self.stop.is_set():
                try:
                    self.scan()
                except (ValueError, OSError, sqlite3.Error) as exc:
                    self.error = str(exc)
                self.stop.wait(1)
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        if self.thread:
            self.thread.join(15)
            if self.thread.is_alive():
                raise RuntimeError('folder watcher is still completing offline validation')
