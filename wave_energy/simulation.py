"""Physical tick orchestration and explicit inter-ledger handoffs."""

from . import electrical, half_tick, heave, hydraulics
from .values import (Rejection, dump, exact, fields, identity, integer, number,
                     pair, require)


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
        if kind == 'hydraulic' and mode == 'joint':
            initial.update(BUILD[kind](config[kind], allow_interval=True))
        else:
            initial.update(BUILD[kind](config[kind]))
    mode = kinds[0] if len(kinds) == 1 else 'joint'
    scene.db.execute('INSERT INTO scenes VALUES (?,?,?,?,0,1)',
                     (scene.name, mode, dump(config), dump(initial)))
    for table, state in initial.items():
        scene.save(table, state)
    return dict(mode=mode, initial=initial)


def step(scene, mode, data, checkpoint):
    names = ('tick', 'sample_id', *STEP[mode])
    if mode == 'joint' and 'allocation' in data:
        names += ('allocation',)
    fields(data, *BASE, *names)
    if scene.row['mode'] != mode:
        raise Rejection('WRONG_STEP_OWNER', owner=scene.row['mode'])
    tick = integer(data, 'tick', 0, 9999)
    current = scene.row['tick']
    if tick != current:
        raise Rejection('LATE_TICK' if tick < current else 'SKIPPED_TICK', current=current)
    source = identity(data, 'sample_id')
    if mode in ('hydraulic', 'bus'):
        identity(data, 'source')
    raw = {key: data[key] for key in names[2:]}
    scene.db.execute('INSERT INTO samples VALUES (?,?,?,?,?)',
                     (scene.name, tick, source, 'joint' if mode == 'joint' else mode, dump(raw)))
    c = scene.config()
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
    split = mode == 'joint' and (
        'allocation' in data or c['hydraulic'].get('interval') == 'half')
    if split:
        if c['hydraulic'].get('interval') != 'half':
            raise Rejection('HALF_TICK_NOT_ENABLED')
        return split_step(scene, c, data, tick, source, frame, entries, checkpoint)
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
        bus, states, delivery = electrical.step(c['bus'], scene.state('buses'),
                                                scene.state('critical_loads'),
                                                scene.state('ordinary_loads'), G)
        scene.save('buses', bus)
        for name, state in states.items():
            scene.save(f'{name}_loads', state)
        entries['bus'] = scene.ledger('bus_entries', tick, source,
                                       {k: v for k, v in delivery.items() if k != 'loads'},
                                       mode == 'joint')
        entries['supply'] = scene.ledger('supply_entries', tick, source,
                                          delivery['loads'], True)
    if mode == 'joint':
        old = frame['W'] + exact(frame['cable_before']['U']) + exact(pump['tank_before']['E'])
        old += exact(delivery['before']['S'])
        new = cable['U'] + tank['E'] + bus['S'] + pump['mechanical'] + pump['relief']
        new += gen['loss'] + delivery['served'] + delivery['spill']
        require(old == new, 'joint balance')
        entries['balance'] = dict(input=old, output=new)
    return dict(tick=tick, interval=[tick, tick+1], sample_id=source, entries=entries)


def split_step(scene, c, data, tick, source, frame, entries, checkpoint):
    g = integer(data, 'g', 0, 1000)
    states = {table: scene.state(table) for table in ('cylinders', 'accumulators', 'buses',
                                                      'critical_loads', 'ordinary_loads')}
    ctx = half_tick.Context(c, states, data, frame)
    rows = half_tick.schedule(c, ctx, g)
    chosen = rows[0]
    if 'allocation' in data:
        chosen = half_tick.select(rows, data['allocation'])
    scene.save('floats', ctx.body)
    scene.save('moorings', ctx.cable)
    scene.save('cylinders', chosen.cylinder_after)
    scene.save('accumulators', chosen.second_end)
    scene.save('buses', chosen.bus_end)
    scene.save('critical_loads', chosen.states2['critical'])
    scene.save('ordinary_loads', chosen.states2['ordinary'])
    entries['pump'] = scene.ledger('pump_entries', tick, source,
                                   half_tick.pump_view(chosen.pump), True)
    generation = [half_tick.generation_view(chosen.first_gen, 'first'),
                  half_tick.generation_view(chosen.second_gen, 'second')]
    entries['generation'] = scene.ledger('generation_entries', tick, source,
                                         dict(interval='half', halves=generation), True)
    checkpoint('after_hydraulic')
    entries['bus'] = scene.ledger('bus_entries', tick, source,
                                   dict(interval='half',
                                        halves=[half_tick.bus_view(chosen.first_bus),
                                                half_tick.bus_view(chosen.second_bus)]), True)
    supply = [{'critical': half_tick.load_view(chosen.states1['critical']),
               'ordinary': half_tick.load_view(chosen.states1['ordinary'])},
              {'critical': half_tick.load_view(chosen.states2['critical']),
               'ordinary': half_tick.load_view(chosen.states2['ordinary'])}]
    entries['supply'] = scene.ledger('supply_entries', tick, source,
                                      dict(interval='half', halves=supply), True)
    entries['balance'] = dict(input=pair(chosen.balance[0]),
                              output=pair(chosen.balance[1]))
    return dict(tick=tick, interval=[tick, tick+1], sample_id=source,
                allocation=dict(g1=chosen.g1, g2=chosen.g2),
                default=dict(g1=rows[0].g1, g2=rows[0].g2),
                allocations=[dict(g1=row.g1, g2=row.g2) for row in rows],
                entries=entries)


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
