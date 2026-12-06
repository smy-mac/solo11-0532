"""Physical tick orchestration and explicit inter-ledger handoffs."""

from . import electrical, heave, hydraulics
from .values import Rejection, dump, exact, fields, identity, integer, number, require


BUILD = {'float': heave.create, 'hydraulic': hydraulics.create, 'bus': electrical.create}
BASE = ('scene_id', 'request_id', 'expected_version')
WAVE = ('h', 'F')
STEP = {'float': WAVE, 'joint': (*WAVE, 'g'),
        'hydraulic': ('source', 'd', 'A', 'g'), 'bus': ('source', 'G')}


def create(scene, mode, data):
    fields(data, *BASE, 'config')
    if scene.row:
        raise Rejection('SCENE_EXISTS')
    config = data['config']
    kinds = tuple(BUILD) if mode == 'joint' else (mode,)
    fields(config, *kinds)
    initial = {}
    for kind in kinds:
        initial.update(BUILD[kind](config[kind]))
    scene.db.execute('INSERT INTO scenes VALUES (?,?,?,?,0,1)',
                     (scene.name, mode, dump(config), dump(initial)))
    for table, state in initial.items():
        scene.save(table, state)
    return dict(mode=mode, initial=initial)


def step(scene, mode, data, checkpoint):
    optional = ('g_trial',) if mode == 'joint' else ()
    fields(data, *BASE, 'tick', 'sample_id', *STEP[mode], optional=optional)
    if scene.row['mode'] != mode:
        raise Rejection('WRONG_STEP_OWNER', owner=scene.row['mode'])
    tick = integer(data, 'tick', 0, 9999)
    current = scene.row['tick']
    if tick != current:
        raise Rejection('LATE_TICK' if tick < current else 'SKIPPED_TICK', current=current)
    source = identity(data, 'sample_id')
    raw = {key: data[key] for key in STEP[mode]}
    if 'g_trial' in data:
        raw['g_trial'] = data['g_trial']
    if mode in ('hydraulic', 'bus'):
        identity(data, 'source')
    scene.db.execute('INSERT INTO samples VALUES (?,?,?,?,?)',
                     (scene.name, tick, source, mode, dump(raw)))
    return run_step(scene, mode, data, checkpoint, tick, source, scene.config())


def run_step(scene, mode, data, checkpoint, tick, source, c):
    entries = {}
    parked = False
    if 'float' in c:
        body, cable, frame = heave.step(c['float'], scene.state('floats'),
                                       scene.state('moorings'), data, mode == 'float')
        scene.save('floats', body)
        scene.save('moorings', cable)
        entries['heave'] = scene.ledger('heave_frames', tick, source, frame)
        d, A = frame['d'], frame['A']
        parked = body['mode'] == 'PARKED'
    elif mode == 'hydraulic':
        d = integer(data, 'd', -2000, 2000)
        A = number(data, 'A')
    trial = data.get('g_trial', 'wait') if mode == 'joint' else None
    if 'hydraulic' in c:
        cylinder, tank, pump, gen = hydraulics.step(
            c['hydraulic'], scene.state('cylinders'), scene.state('accumulators'),
            d, A, data, parked)
        scene.save('cylinders', cylinder)
        scene.save('accumulators', tank)
        entries['pump'] = scene.ledger('pump_entries', tick, source, pump, mode == 'joint')
        entries['generation'] = scene.ledger('generation_entries', tick, source, gen, True)
        G = gen['G']
        checkpoint('after_hydraulic')
    elif mode == 'bus':
        G = number(data, 'G')
    if 'bus' in c:
        bus_state, critical, ordinary = (scene.state('buses'),
                                         scene.state('critical_loads'),
                                         scene.state('ordinary_loads'))
        electrical.validate(bus_state, critical, ordinary, trial)
        bus, states, delivery = electrical.step(c['bus'], bus_state, critical, ordinary,
                                                G, trial)
        scene.save('buses', bus)
        for name, state in states.items():
            scene.save(f'{name}_loads', state)
        entries['bus'] = scene.ledger('bus_entries', tick, source,
                                       {k: v for k, v in delivery.items() if k != 'loads'},
                                       mode == 'joint')
        entries['supply'] = scene.ledger('supply_entries', tick, source,
                                          delivery['loads'], True)
        if trial not in (None, 'wait'):
            entries['trial'] = scene.ledger('trial_entries', tick, source, dict(
                action=trial, targets=list(electrical.closed_names(trial)),
                attempted=delivery['attempted'], picked_up=delivery['picked_up'],
                critical=states['critical']['mode'], ordinary=states['ordinary']['mode'],
                reasons={name: row['reason'] for name, row in delivery['loads'].items()}),
                True)
    if mode == 'joint':
        old = frame['W'] + exact(frame['cable_before']['U']) + exact(pump['tank_before']['E'])
        old += exact(delivery['before']['S'])
        new = cable['U'] + tank['E'] + bus['S'] + pump['mechanical'] + pump['relief']
        new += gen['loss'] + delivery['served'] + delivery['spill']
        new += delivery['attempted']
        require(old == new, 'joint balance')
        entries['balance'] = dict(input=old, output=new)
    return dict(tick=tick, interval=[tick, tick+1], sample_id=source, entries=entries)


def change(scene, action, data, version):
    params = {'float resume': ('generation',), 'hydraulic fault': ('valve',),
              'hydraulic repair': ('evidence_id', 'repair_generation', 'lock_generation',
                                   'valve', 'bench_passed'), 'bus rearm': ('load',)}
    fields(data, *BASE, *params[action])
    mode = action.split()[0]
    if mode not in scene.config():
        raise Rejection('ASSET_NOT_FOUND', asset=mode)
    evidence = None
    required = None
    if action == 'float resume':
        table = 'floats'
        before = scene.state(table)
        cylinder = scene.state('cylinders')
        after = heave.resume(before, data, cylinder is not None and cylinder['locked'])
    elif mode == 'hydraulic':
        table = 'cylinders'
        before = scene.state(table)
        if action == 'hydraulic fault':
            after = hydraulics.fault(before, data)
        else:
            evidence = identity(data, 'evidence_id')
            after = hydraulics.repair(before, data)
    else:
        after, required = electrical.rearm(scene.state('buses'), scene.state('critical_loads'),
                                            scene.state('ordinary_loads'), data)
        table = f"{after['name']}_loads"
        before = scene.state(table)
    scene.save(table, after)
    result = dict(action=action, before=before, after=after, evidence_id=evidence)
    if required is not None:
        result['required'] = required
    scene.db.execute('INSERT INTO maintenance VALUES (?,?,?,?,?,?)',
                     (scene.name, version, scene.row['tick'], action, evidence, dump(result)))
    return result
