"""Rebuild accepted events in a disposable SQLite database and compare rows."""
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .service import failure, write
from .store import ASSETS, LEDGERS, connect, initialize


# Derived receipts are compared for the original committed identities. Rejections
# and alias receipts do not drive the physical replay.
PROJECTIONS = {
    'samples': 'tick', **dict.fromkeys(LEDGERS, 'tick'),
    'maintenance': 'version', **dict.fromkeys(ASSETS, 'scene_id'), 'scenes': 'scene_id',
    'shift_sheets': 'sheet_id', 'shift_outcomes': 'tick',
}


def compare(db, replay, name):
    differences = []
    head = replay.execute('SELECT tick FROM scenes WHERE scene_id=?', (name,)).fetchone()
    for priority, (table, key) in enumerate(PROJECTIONS.items()):
        query = f'SELECT * FROM {table} WHERE scene_id=? ORDER BY {key}'
        live = {row[key]: dict(row) for row in db.execute(query, (name,))}
        rebuilt = {row[key]: dict(row) for row in replay.execute(query, (name,))}
        for identity in sorted(live.keys() | rebuilt.keys()):
            actual, expected = live.get(identity), rebuilt.get(identity)
            if actual == expected:
                continue
            row = expected or actual
            tick = row.get('tick')
            if tick is None:
                tick = head['tick'] if head else 0
            columns = [col for col in row if actual is None or expected is None
                       or actual[col] != expected[col]]
            differences.append((tick, priority, identity,
                                dict(object=table, tick=tick, key=identity, columns=columns,
                                     actual=actual, expected=expected)))
    return differences


def audit(db, name=None):
    db.execute('BEGIN')
    try:
        names = [row[0] for row in db.execute('SELECT scene_id FROM scenes ORDER BY scene_id')
                 if name is None or row[0] == name]
        if name is not None and not names:
            return failure('SCENE_NOT_FOUND')
        facts = db.execute('SELECT * FROM facts ORDER BY seq')
        with TemporaryDirectory(prefix='wave-audit-') as temp:
            with closing(connect(Path(temp) / 'replay.sqlite')) as replay:
                initialize(replay)
                count = 0
                discrepancies = []
                for fact in facts:
                    scene = fact['scene_id']
                    if scene not in names:
                        continue
                    try:
                        result = write(replay, fact['command'], json.loads(fact['payload']))
                    except (TypeError, ValueError, KeyError) as error:
                        result = failure('INVALID_FACT', detail=str(error))
                    if not result['ok'] or result['version'] != fact['version']:
                        return failure('AUDIT_MISMATCH', scene_id=scene, object='facts',
                                       tick=fact['tick'], result=result)
                    query = 'SELECT * FROM receipts WHERE scene_id=? AND request_id=?'
                    key = (scene, fact['request_id'])
                    if db.execute(query, key).fetchone() != replay.execute(query, key).fetchone():
                        discrepancies.append((fact['tick'], len(PROJECTIONS), scene,
                                              dict(scene_id=scene, object='receipts',
                                                   tick=fact['tick'], key=fact['request_id'])))
                    actual_fact = replay.execute('SELECT * FROM facts WHERE scene_id=? AND version=?',
                                                 (scene, fact['version'])).fetchone()
                    if any(fact[k] != actual_fact[k] for k in fact.keys() if k != 'seq'):
                        return failure('AUDIT_MISMATCH', scene_id=scene, object='facts', tick=fact['tick'])
                    count += 1
                for scene in names:
                    for tick, priority, _, row in compare(db, replay, scene):
                        discrepancies.append((tick, priority, scene, dict(row, scene_id=scene)))
                if discrepancies:
                    return failure('AUDIT_MISMATCH', **min(discrepancies, key=lambda x: x[:3])[3])
                return dict(ok=True, scenes=names, committed_facts=count)
    finally:
        db.rollback()
