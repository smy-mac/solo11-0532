"""Transactional command dispatch and idempotency."""
import json
import sqlite3

from . import simulation, trim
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


TRIM_VERBS = ('open', 'move', 'close')


def parse_command(command):
    """Split a command into ``(mode, action)``, accepting trim aliases."""
    parts = command.split()
    if len(parts) == 2:
        mode, action = parts
        if mode == 'trim' and action in TRIM_VERBS:
            return 'joint', f'trim-{action}'
        return mode, action
    if (len(parts) == 3 and parts[0] == 'joint' and parts[1] == 'trim'
            and parts[2] in TRIM_VERBS):
        return 'joint', f'trim-{parts[2]}'
    raise Rejection('INVALID_OBJECT', command=command)


def execute(scene, command, data, checkpoint):
    mode, action = parse_command(command)
    current = scene.row['version'] if scene.row else 0
    expected = integer(data, 'expected_version', 0, 2**63 - 2)
    if expected != current:
        raise Rejection('VERSION_CONFLICT', current=current)
    if action.startswith('trim-'):
        if action not in trim.WRITE_ACTIONS:
            raise Rejection('INVALID_OBJECT', command=command)
        if not scene.row:
            raise Rejection('SCENE_NOT_FOUND')
        if action == 'trim-open':
            result = trim.open_order(scene, data)
        elif action == 'trim-move':
            result = trim.apply_move(scene, data)
        else:
            result = trim.close_order(scene, data)
        tick = next_tick = scene.row['tick']
        scene.db.execute('UPDATE scenes SET version=?,tick=? WHERE scene_id=?',
                         (current + 1, next_tick, scene.name))
    elif action == 'create':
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


def trim_query(db, data):
    """Read-only trim query: current order, usage and live recommended route."""
    try:
        name = identity(data, 'scene_id')
    except Rejection as error:
        return failure(error.code, **error.details)
    try:
        projection = trim.view(db, name)
        if projection is None:
            return failure('TRIM_ORDER_NOT_FOUND', scene_id=name)
        return dict(ok=True, scene_id=name, **projection)
    except Rejection as error:
        return failure(error.code, scene_id=name, **error.details)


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


def show(db, mode, name, request=None, tick=None):
    scene = Scene(db, name)
    if request is not None:
        receipt = db.execute('SELECT * FROM receipts WHERE scene_id=? AND request_id=?',
                             (name, request)).fetchone()
        if receipt is None:
            return failure('RECEIPT_NOT_FOUND')
        return dict(ok=True, command=receipt['command'], payload=json.loads(receipt['payload']),
                    receipt=json.loads(receipt['result']))
    if not scene.row:
        return failure('SCENE_NOT_FOUND')
    if mode == 'trim':
        projection = trim.view(db, name)
        if projection is None:
            return failure('TRIM_ORDER_NOT_FOUND', scene_id=name)
        return dict(ok=True, scene_id=name, mode='trim', version=scene.row['version'],
                    next_tick=scene.row['tick'], trim=projection)
    if mode == 'joint' and scene.row['mode'] != mode or mode != 'joint' and mode not in scene.config():
        return failure('ASSET_NOT_FOUND', asset=mode)
    tables = (*ASSETS, *LEDGERS) if mode == 'joint' else ASSET_VIEW[mode]
    state = {table: scene.state(table) for table in tables if table in ASSETS}
    history = {table: scene.records(table) for table in (*tables, 'samples', 'maintenance')
               if table not in ASSETS}
    if tick is not None:
        history = {table: [row for row in rows if row['tick'] == tick]
                   for table, rows in history.items()}
    result = dict(ok=True, scene_id=name, mode=scene.row['mode'], version=scene.row['version'],
                  next_tick=scene.row['tick'], config=scene.config(),
                  initial=json.loads(scene.row['initial']), state=state, history=history)
    if mode == 'joint':
        result['trim'] = trim.view(db, name)
    return result
