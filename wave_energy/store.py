"""SQLite schema and scene-scoped persistence."""
import json
import sqlite3
from pathlib import Path

from .values import dump


ASSETS = ('floats', 'moorings', 'cylinders', 'accumulators', 'buses',
          'critical_loads', 'ordinary_loads')
LEDGERS = {'heave_frames': None, 'pump_entries': 'heave_frames',
           'generation_entries': 'pump_entries', 'bus_entries': 'generation_entries',
           'supply_entries': 'bus_entries'}
SCHEMA = Path(__file__).with_name('schema.sql')


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def initialize(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == 1:
        return
    if version != 0:
        raise sqlite3.DatabaseError(f'Unsupported schema version {version}')
    db.executescript(SCHEMA.read_text(encoding='utf-8'))


class Scene:
    def __init__(self, db, name):
        self.db, self.name = db, name
        self.row = db.execute('SELECT * FROM scenes WHERE scene_id=?', (name,)).fetchone()

    def config(self):
        return json.loads(self.row['config'])

    def state(self, table):
        row = self.db.execute(f'SELECT payload FROM {table} WHERE scene_id=?',
                              (self.name,)).fetchone()
        return json.loads(row['payload']) if row else None

    def save(self, table, payload):
        self.db.execute(f'''INSERT INTO {table} VALUES (?,?)
                         ON CONFLICT(scene_id) DO UPDATE SET payload=excluded.payload''',
                        (self.name, dump(payload)))

    def ledger(self, table, tick, source, payload, upstream=False):
        prior = tick if upstream else None
        self.db.execute(f'INSERT INTO {table} VALUES (?,?,?,?,?)',
                        (self.name, tick, source, prior, dump(payload)))
        return dict(scene_id=self.name, table=table, tick=tick, source_id=source,
                    upstream={'table': LEDGERS[table], 'tick': prior,
                              'scene_id': self.name} if upstream else None, **payload)

    def records(self, table):
        rows = self.db.execute(f'SELECT * FROM {table} WHERE scene_id=? ORDER BY 2',
                               (self.name,))
        return [{k: json.loads(v) if k in ('payload', 'result') else v
                 for k, v in dict(row).items()} for row in rows]
