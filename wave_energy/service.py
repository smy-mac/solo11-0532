"""Transactional command dispatch and idempotency."""
import json
import sqlite3

from . import half_tick, simulation
from .store import ASSETS, LEDGERS, Scene
from .values import InvariantError, Rejection, dump, identity, integer



def failure(code, **details):
    return dict(ok=False, code=code, **details)


def business_payload(data):
    return dump({key: value for key, value in data.items()
                 if key not in ('request_id', 'expected_version')})


def lookup_evidence(scene, command, data):
    if not scene.row:
        return None
    if command.endswith(' step'):
        name = 'sample_id'
        query = '''SELECT f.command, f.payload, r.result FROM samples e
                   JOIN facts f ON f.scene_id=e.scene_id AND f.tick=e.tick
                                  AND f.command LIKE '% step'
                   JOIN receipts r USING(scene_id, request_id)
                   WHERE e.scene_id=? AND e.source_id=?'''
    elif command == 'hydraulic repair':
        name = 'evidence_id'
        query = '''SELECT f.command, f.payload, r.result FROM maintenance e
                   JOIN facts f USING(scene_id, version)
                   JOIN receipts r USING(scene_id, request_id)
                   WHERE e.scene_id=? AND e.evidence_id=?'''
    else:
        return None
    evidence = identity(data, name)
    row = scene.db.execute(query, (scene.name, evidence)).fetchone()
    if row:
        if row['command'] != command or business_payload(json.loads(row['payload'])) != business_payload(data):
            raise Rejection('EVIDENCE_CONFLICT', field=name, evidence=evidence)
        return json.loads(row['result'])
    return None


def execute(scene, command, data, checkpoint):
    try:
        mode, action = command.split()
    except ValueError:
        raise Rejection('INVALID_FIELDS', missing=[], extra=[])
    current = scene.row['version'] if scene.row else 0
    expected = integer(data, 'expected_version', 0, 2**63 - 2)
    if expected != current:
        raise Rejection('VERSION_CONFLICT', current=current)
    if action == 'create':
        result = simulation.create(scene, mode, data)
        next_tick = tick = 0
    else:
        if not scene.row:
            raise Rejection('SCENE_NOT_FOUND')
        tick = scene.row['tick']
        if action == 'step':
            result = simulation.step(scene, mode, data, checkpoint)
            next_tick = tick + 1
        else:
            result = simulation.change(scene, command, data, current + 1)
            next_tick = tick
        scene.db.execute('UPDATE scenes SET version=?,tick=? WHERE scene_id=?',
                         (current+1, next_tick, scene.name))
    scene.db.execute('''INSERT INTO facts(scene_id,version,tick,command,request_id,payload)
                       VALUES (?,?,?,?,?,?)''',
                     (scene.name, current+1, tick, command, data['request_id'], dump(data)))
    return dict(ok=True, scene_id=scene.name, request_id=data['request_id'],
                version=current+1, next_tick=next_tick, **result)


def no_checkpoint(_phase):
    pass


def write(db, command, data, checkpoint=no_checkpoint):
    try:
        if not isinstance(data, dict):
            raise Rejection('INVALID_OBJECT')
        name, rid = identity(data, 'scene_id'), identity(data, 'request_id')
    except Rejection as error:
        return failure(error.code, **error.details)
    body = dump(data)
    began = False
    try:
        db.execute('BEGIN IMMEDIATE')
        began = True
        prior = db.execute('SELECT * FROM receipts WHERE scene_id=? AND request_id=?',
                           (name, rid)).fetchone()
        if prior:
            result = (json.loads(prior['result']) if prior['command'] == command
                      and prior['payload'] == body else failure('REQUEST_CONFLICT'))
        else:
            scene = Scene(db, name)
            db.execute('SAVEPOINT operation')
            try:
                result = lookup_evidence(scene, command, data)
                if result is None:
                    result = execute(scene, command, data, checkpoint)
            except Rejection as error:
                db.execute('ROLLBACK TO operation')
                result = failure(error.code, scene_id=name, request_id=rid,
                                 version=scene.row['version'] if scene.row else 0,
                                 next_tick=scene.row['tick'] if scene.row else 0,
                                 **error.details)
            db.execute('RELEASE operation')
            db.execute('INSERT INTO receipts VALUES (?,?,?,?,?)',
                       (name, rid, command, body, dump(result)))
        db.commit()
        return json.loads(dump(result))
    except (sqlite3.Error, InvariantError) as error:
        code = 'INTERNAL_INVARIANT' if isinstance(error, InvariantError) else 'STORAGE_ERROR'
        return failure(code, detail=str(error))
    finally:
        if began and db.in_transaction:
            db.rollback()


ASSET_VIEW = {'float': ('floats', 'moorings', 'heave_frames'),
              'hydraulic': ('cylinders', 'accumulators', 'pump_entries', 'generation_entries'),
              'bus': ('buses', 'critical_loads', 'ordinary_loads', 'bus_entries', 'supply_entries')}


def preview(db, name, data):
    """Read-only trial of the split schedules for the current tick and sample."""
    from . import heave
    from .values import fields
    scene = Scene(db, name)
    trimmed = {key: value for key, value in data.items() if key != 'scene_id'}
    fields(trimmed, 'tick', 'sample_id', 'h', 'F', 'g')
    if not scene.row or scene.row['mode'] != 'joint':
        return failure('SCENE_NOT_FOUND' if not scene.row else 'ASSET_NOT_FOUND', asset='joint')
    tick = integer(data, 'tick', 0, 9999)
    if tick != scene.row['tick']:
        return failure('LATE_TICK' if tick < scene.row['tick'] else 'SKIPPED_TICK',
                       current=scene.row['tick'])
    source = identity(data, 'sample_id')
    try:
        g = integer(data, 'g', 0, 1000)
        c = scene.config()
        if c['hydraulic'].get('interval') != 'half':
            raise Rejection('HALF_TICK_NOT_ENABLED')
        body, cable, frame = heave.step(c['float'], scene.state('floats'),
                                        scene.state('moorings'), data, False)
        states = {table: scene.state(table) for table in
                  ('cylinders', 'accumulators', 'buses', 'critical_loads', 'ordinary_loads')}
        trial = half_tick.preview(c, half_tick.Context(c, states, data, frame), g)
    except Rejection as error:
        return failure(error.code, **error.details)
    return dict(ok=True, scene_id=name, mode='joint', tick=tick, sample_id=source,
                next_tick=scene.row['tick'], version=scene.row['version'], **trial)


def show(db, mode, name, request=None, tick=None):
    scene = Scene(db, name)
    if not scene.row:
        return failure('SCENE_NOT_FOUND')
    if mode == 'joint' and scene.row['mode'] != mode or mode != 'joint' and mode not in scene.config():
        return failure('ASSET_NOT_FOUND', asset=mode)
    if request is not None:
        receipt = db.execute('SELECT * FROM receipts WHERE scene_id=? AND request_id=?',
                             (name, request)).fetchone()
        if receipt is None:
            return failure('RECEIPT_NOT_FOUND')
        result = dict(ok=True, scene_id=name, mode=scene.row['mode'], version=scene.row['version'],
                      next_tick=scene.row['tick'], command=receipt['command'],
                      payload=json.loads(receipt['payload']),
                      receipt=json.loads(receipt['result']))
        if mode == 'joint' and receipt['command'] == 'joint step':
            result['executed'] = replay_allocation(db, scene, receipt)
        return result
    tables = (*ASSETS, *LEDGERS) if mode == 'joint' else ASSET_VIEW[mode]
    state = {table: scene.state(table) for table in tables if table in ASSETS}
    history = {table: scene.records(table) for table in (*tables, 'samples', 'maintenance')
               if table not in ASSETS}
    if tick is not None:
        history = {table: [row for row in rows if row['tick'] == tick]
                   for table, rows in history.items()}
    return dict(ok=True, scene_id=name, mode=scene.row['mode'], version=scene.row['version'],
                next_tick=scene.row['tick'], config=scene.config(),
                initial=json.loads(scene.row['initial']), state=state, history=history)


def replay_allocation(db, scene, receipt):
    """Report the half allocation recorded by a committed joint receipt."""
    result = json.loads(receipt['result'])
    if not result.get('ok'):
        return None
    tick = result.get('tick')
    rows = {table: [row['payload'] for row in scene.records(table) if row['tick'] == tick]
            for table in ('generation_entries', 'bus_entries', 'supply_entries')}
    generation = (rows['generation_entries'] or [{}])[0]
    if generation.get('interval') != 'half':
        return dict(interval='whole', tick=tick, allocation=result.get('allocation'),
                    entries={table: rows[table] for table in rows})
    halves = generation.get('halves') or [{}, {}]
    return dict(interval='half', tick=tick,
                allocation=dict(g1=halves[0].get('g'), g2=halves[1].get('g')),
                generation=halves, bus=rows['bus_entries'], supply=rows['supply_entries'])
