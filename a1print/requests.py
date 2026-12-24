"""Independent print requests and physical units referencing one immutable 3MF."""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import uuid
from collections.abc import Callable

from .slicer import Job


def unit_identity(request_id: str, copy_index: int, plate: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f'a1print/{request_id}/{copy_index}/{plate}').hex


class RequestLedger:
    """Mixin for the shared SQLite connection and data catalog in WatchLedger."""

    def connect(self) -> sqlite3.Connection:
        raise NotImplementedError

    @staticmethod
    def initialize_requests(db: sqlite3.Connection) -> None:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, data_id TEXT NOT NULL REFERENCES print_data(id),
                copies INTEGER NOT NULL, selection TEXT NOT NULL, state TEXT NOT NULL,
                created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS request_units (
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(id),
                copy_index INTEGER NOT NULL, plate TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'waiting', attempt TEXT, options TEXT,
                UNIQUE(request_id, copy_index, plate)
            );
        ''')

    @staticmethod
    def _selection(db: sqlite3.Connection, data_id: str, plates: list[str] | None) -> list[str]:
        available = [p['plate'] for p in db.execute('SELECT plate FROM data_plates WHERE data_id=? ORDER BY rowid', (data_id,))]
        if not available:
            raise ValueError('印刷データが見つかりません。')
        if plates is None:
            return available
        if (not isinstance(plates, list) or not plates or any(not isinstance(p, str) for p in plates)
                or len(set(plates)) != len(plates) or not set(plates) <= set(available)):
            raise ValueError('保存済みデータのプレートを選択してください。')
        return [plate for plate in available if plate in plates]

    @staticmethod
    def _insert_request(db: sqlite3.Connection, data_id: str, copies: int,
                        plates: list[str] | None, *, state: str = 'draft') -> str:
        if type(copies) is not int or not 1 <= copies <= 100:
            raise ValueError('印刷回数は1〜100で指定してください。')
        selection = RequestLedger._selection(db, data_id, plates)
        identity = uuid.uuid4().hex
        db.execute('INSERT INTO requests(id,data_id,copies,selection,state) VALUES (?,?,?,?,?)',
                   (identity, data_id, copies, json.dumps(selection), state))
        db.executemany('INSERT INTO request_units(id,request_id,copy_index,plate) VALUES (?,?,?,?)',
                       [(unit_identity(identity, number, plate), identity, number, plate)
                        for number in range(1, copies + 1) for plate in selection])
        return identity

    def create_request(self, data_id: str, copies: int = 1, plates: list[str] | None = None) -> str:
        with closing(self.connect()) as db, db:
            return self._insert_request(db, data_id, copies, plates)

    def discard_draft(self, identity: str) -> None:
        with closing(self.connect()) as db, db:
            row = db.execute('SELECT state FROM requests WHERE id=?', (identity,)).fetchone()
            if row and row['state'] == 'draft':
                db.execute('DELETE FROM request_units WHERE request_id=?', (identity,))
                db.execute('DELETE FROM requests WHERE id=?', (identity,))

    def request(self, identity: str) -> dict:
        with closing(self.connect()) as db:
            row = db.execute('SELECT * FROM requests WHERE id=?', (identity,)).fetchone()
            if row is None:
                raise ValueError('印刷依頼が見つかりません。')
            result = dict(row)
            result['selection'] = json.loads(result['selection'])
            order = {plate: index for index, plate in enumerate(result['selection'])}
            units = [dict(u) for u in db.execute('SELECT * FROM request_units WHERE request_id=?', (identity,))]
            result['units'] = sorted(units, key=lambda u: (u['copy_index'], order[u['plate']]))
            for unit in result['units']:
                unit['options'] = json.loads(unit['options']) if unit['options'] else None
            return result

    def requests_for(self, data_id: str) -> list[dict]:
        with closing(self.connect()) as db:
            identities = [r['id'] for r in db.execute('SELECT id FROM requests WHERE data_id=? ORDER BY created,rowid', (data_id,))]
        return [self.request(identity) for identity in identities]

    def pending_requests(self) -> list[str]:
        with closing(self.connect()) as db:
            return [r['id'] for r in db.execute("SELECT id FROM requests WHERE state='captured' ORDER BY created,rowid")]

    def queued(self, identity: str) -> None:
        with closing(self.connect()) as db, db:
            db.execute("UPDATE requests SET state='queued' WHERE id=? AND state IN ('captured','draft')", (identity,))

    @staticmethod
    def _sync_request(db: sqlite3.Connection, identity: str) -> bool:
        states = [row['state'] for row in db.execute('SELECT state FROM request_units WHERE request_id=?', (identity,))]
        if not states:
            raise ValueError('print request has no units')
        current = db.execute('SELECT state FROM requests WHERE id=?', (identity,)).fetchone()['state']
        if current == 'cancelled' or (current in {'captured', 'draft'} and all(s == 'waiting' for s in states)):
            return False
        state = ('finished' if all(s == 'finished' for s in states) else 'blocked' if 'unknown' in states else
                 'running' if 'running' in states else 'queued')
        db.execute('UPDATE requests SET state=? WHERE id=?', (state, identity))
        return state == 'finished'

    def sync_entries(self, original: list[dict], updated: list[dict], save: Callable[[list[dict]], None]) -> None:
        """Commit copy-count edits/cancellations with the reservation write inside the transaction."""
        old = {e['request_id']: e for e in original if e.get('data_id')}
        new = {e['request_id']: e for e in updated if e.get('data_id')}
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for identity, entry in new.items():
                previous = old.get(identity)
                if previous is None or previous['copies'] == entry['copies']:
                    continue
                if entry.get('unit_ids'):
                    raise ValueError('残りの再予約は回数を変更できません。新しい印刷依頼を作ってください。')
                request = db.execute('SELECT * FROM requests WHERE id=?', (identity,)).fetchone()
                if request is None or request['state'] != 'queued' or db.execute(
                        "SELECT 1 FROM request_units WHERE request_id=? AND (state!='waiting' OR attempt IS NOT NULL)", (identity,)).fetchone():
                    raise ValueError('実行した依頼の回数は変更できません。新しい印刷依頼を作ってください。')
                selection = json.loads(request['selection'])
                db.execute('DELETE FROM request_units WHERE request_id=?', (identity,))
                db.executemany('INSERT INTO request_units(id,request_id,copy_index,plate) VALUES (?,?,?,?)',
                               [(unit_identity(identity, number, plate), identity, number, plate)
                                for number in range(1, entry['copies'] + 1) for plate in selection])
                db.execute('UPDATE requests SET copies=? WHERE id=?', (entry['copies'], identity))
            for identity in old.keys() - new.keys():
                db.execute("UPDATE requests SET state='cancelled' WHERE id=? AND state!='finished'", (identity,))
            save(updated)

    def reserve(self, jobs: list[Job], attempt: str) -> None:
        watched = [job for job in jobs if job.data_id]
        identities = [job.unit_id for job in watched]
        if None in identities or len(set(identities)) != len(identities):
            raise ValueError('each watched execution needs a unique unit ID')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for job in watched:
                row = db.execute('SELECT u.*,r.data_id,r.state AS request_state,d.sha256 AS data_hash FROM request_units u '
                                 'JOIN requests r ON r.id=u.request_id JOIN print_data d ON d.id=r.data_id WHERE u.id=?', (job.unit_id,)).fetchone()
                if (row is None or row['data_id'] != job.data_id or row['request_id'] != job.request_id
                        or row['copy_index'] != job.copy_index or row['plate'] != job.plate
                        or row['data_hash'] != job.sha256
                        or row['state'] != 'waiting' or row['attempt'] not in (None, attempt)
                        or row['request_state'] not in {'queued', 'blocked'}):
                    raise ValueError('印刷済み・結果不明・取消済みの実行は開始できません。残りを再予約してください。')
            for job in watched:
                options = {'use_ams': job.use_ams, 'ams_mapping': list(job.ams_mapping),
                           'speed_percent': job.speed_percent}
                db.execute('UPDATE request_units SET attempt=?,options=? WHERE id=?',
                           (attempt, json.dumps(options), job.unit_id))

    def outcome(self, identity: str, state: str, attempt: str) -> None:
        if state not in {'running', 'finished'}:
            raise ValueError('invalid print outcome')
        with closing(self.connect()) as db, db:
            row = db.execute('SELECT u.*,r.data_id FROM request_units u JOIN requests r ON r.id=u.request_id WHERE u.id=?', (identity,)).fetchone()
            expected = {'waiting', 'running'} if state == 'running' else {'running', 'finished'}
            if row is None or row['attempt'] != attempt or row['state'] not in expected:
                raise ValueError('outcome does not match a reserved physical unit')
            db.execute('UPDATE request_units SET state=? WHERE id=?', (state, identity))
            complete = self._sync_request(db, row['request_id'])
            if complete:
                self._sync_data(db)
        if complete:
            self.archive_printed(row['data_id'])

    @staticmethod
    def _sync_data(db: sqlite3.Connection) -> None:
        db.execute("UPDATE print_data SET state='printed' WHERE NOT EXISTS ("
                   "SELECT 1 FROM data_plates p WHERE p.data_id=print_data.id AND NOT EXISTS ("
                   "SELECT 1 FROM request_units u JOIN requests r ON r.id=u.request_id "
                   "WHERE r.data_id=p.data_id AND u.plate=p.plate AND u.state='finished')) "
                   "AND EXISTS (SELECT 1 FROM requests WHERE data_id=print_data.id AND state='finished')")

    def end_attempt(self, attempt: str) -> None:
        with closing(self.connect()) as db, db:
            affected = [r['request_id'] for r in db.execute('SELECT DISTINCT request_id FROM request_units WHERE attempt=?', (attempt,))]
            db.execute("UPDATE request_units SET state='unknown' WHERE attempt=? AND state='running'", (attempt,))
            db.execute("UPDATE request_units SET attempt=NULL WHERE attempt=? AND state='waiting'", (attempt,))
            for identity in affected:
                self._sync_request(db, identity)

    def requeue(self, entries: list[dict]) -> None:
        """Release only explicitly recovered units; finished copies stay finished."""
        with closing(self.connect()) as db, db:
            for entry in entries:
                if not entry.get('data_id'):
                    continue
                identity = entry['request_id']
                units = entry.get('unit_ids')
                if not isinstance(units, list) or len(units) != len(entry['plates']):
                    raise ValueError('recovery must identify every physical unit')
                for unit_id, plate in zip(units, entry['plates']):
                    row = db.execute('SELECT * FROM request_units WHERE id=?', (unit_id,)).fetchone()
                    if row is None or row['request_id'] != identity or row['plate'] != plate or row['state'] in {'finished', 'running'}:
                        raise ValueError('completed/active units cannot be requeued')
                    db.execute("UPDATE request_units SET state='waiting',attempt=NULL WHERE id=?", (unit_id,))
                db.execute("UPDATE requests SET state='queued' WHERE id=?", (identity,))
                self._sync_request(db, identity)
