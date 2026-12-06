"""Winch-driven, instalment-based relocation work orders (移位工单).

A trim order is opened on a ``PARKED`` joint-scene float in its current storm
generation.  The crew fills in a target height, at most six allowed integer
docking heights (the target among them), a move cap (<= 6), the winch work
budget in joules and the positive piston stroke ``L - x`` that must remain at
handover.  One scene has at most one active order.

Routing is a pure exact-Fraction search over the allowed docking heights.  The
stable recommendation basis is ``MIN_WORK``: among all routes that finish at the
target with the required remaining stroke inside the remaining move and work
caps, pick the smallest total minimum winch work, then the fewest moves, then
the lexicographically smallest stop sequence.  The query never writes; an actual
move is admitted only when the proposed step itself settles and *some*
completion still exists afterwards.  Only the one reported move is ever posted.

Each move reuses the two production physical relations:

* :func:`wave_energy.heave.mooring` for the height-dependent cable elastic energy
  ``U(z) = K * max(0, z - s)^2 / 2000``;
* :mod:`wave_energy.hydraulics` for the stroke-clamped piston displacement and
  the accumulator energy ``E(v) = P0*v + k*v**2/2``.

A trim move always completes the whole integer-cell positive pumping that the
clamped stroke allows (``q = max(0, x1 - x)`` litres): the valve must be
healthy and unlocked and the accumulator must have room for all ``q`` litres;
relief is never used.  The minimum winch work is
``max(0, (U(z') - U(z)) + (E(v+q) - E(v)))``; any surplus of cable-released
energy on a downward move is booked as dissipation and never refunded to the
order budget.  Trim moves do not advance the wave tick, do not generate and do
not settle the bus.
"""
import json
from fractions import Fraction

from . import heave, hydraulics
from .store import Scene
from .values import Rejection, clamp, dump, exact, fields, integer, number, require

ZERO = Fraction(0, 1)

MAX_STOPS = 6
MAX_MOVES = 6

BASIS_MIN_WORK = 'MIN_WORK'

BASE_FIELDS = ('scene_id', 'request_id', 'expected_version')
OPEN_FIELDS = (*BASE_FIELDS, 'target', 'stops', 'max_moves', 'budget', 'min_margin')
MOVE_FIELDS = (*BASE_FIELDS, 'to')
CLOSE_FIELDS = (*BASE_FIELDS,)

WRITE_ACTIONS = ('trim-open', 'trim-move', 'trim-close')


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _definition(row):
    definition = json.loads(row['definition'])
    definition['budget'] = exact(definition['budget'])
    return definition


def _order_row(db, name, active_only=False):
    if active_only:
        return db.execute(
            "SELECT * FROM trim_orders WHERE scene_id=? AND status='ACTIVE' "
            'ORDER BY version DESC LIMIT 1', (name,)).fetchone()
    return db.execute(
        'SELECT * FROM trim_orders WHERE scene_id=? ORDER BY version DESC LIMIT 1',
        (name,)).fetchone()


def _move_rows(db, name, order_id):
    return db.execute(
        'SELECT * FROM trim_moves WHERE scene_id=? AND order_id=? ORDER BY seq',
        (name, order_id)).fetchall()


def _usage(rows):
    work = ZERO
    dissipation = ZERO
    for row in rows:
        frame = json.loads(row['payload'])
        work += exact(frame['work'])
        dissipation += exact(frame['dissipation'])
    return dict(moves=len(rows), work=work, dissipation=dissipation)


def _current(scene, ch):
    body = scene.state('floats')
    cylinder = scene.state('cylinders')
    tank = scene.state('accumulators')
    if body is None or cylinder is None or tank is None:
        raise Rejection('SCENE_NOT_FOUND')
    margin = ch['L'] - cylinder['x']
    return body, cylinder, tank, dict(
        z=body['z'], mode=body['mode'], generation=body['generation'], calm=body['calm'],
        x=cylinder['x'], L=ch['L'], margin=margin, valve=cylinder['valve'],
        locked=bool(cylinder['locked']), v=tank['v'], M=ch['M'],
        cable_U=exact(scene.state('moorings')['U']), tank_E=exact(tank['E']),
        pressure=exact(tank['pressure']))


def _step_summary(frame):
    return {key: frame[key] for key in (
        'to', 'd', 'z_before', 'z_after', 'x_before', 'x_after', 'q', 'refill',
        'discarded', 'v_before', 'v_after', 'dU', 'dE', 'work', 'dissipation',
        'margin_after')}


# ---------------------------------------------------------------------------
# Physical settlement of one winch move
# ---------------------------------------------------------------------------

def settle_move(cf, ch, z, x, v, to, cylinder):
    """Settle one reported docking height along the heave/hydraulic relations.

    Returns the exact settlement frame.  Raises :class:`Rejection` when the
    move cannot be performed under the trim rules (faulty/locked valve or
    insufficient accumulator room).
    """
    if cylinder.get('locked'):
        raise Rejection('TRIM_LOCKED', lock_generation=cylinder.get('lock_generation', 0),
                        valve=cylinder.get('valve'))
    if cylinder.get('valve') != 'HEALTHY':
        raise Rejection('TRIM_VALVE_FAULT', valve=cylinder.get('valve'))
    if type(to) is not int:
        raise Rejection('INVALID_INTEGER', field='to')

    d = to - z
    x1 = clamp(x + d, 0, ch['L'])
    q = max(0, x1 - x)
    room = ch['M'] - v
    if q > room:
        raise Rejection('TRIM_TANK_ROOM', q=q, room=room, v=v, M=ch['M'])

    cable_before = heave.mooring(cf, z)
    cable_after = heave.mooring(cf, to)
    u_before = exact(cable_before['U'])
    u_after = exact(cable_after['U'])
    e_before = hydraulics.energy(ch, v)
    e_after = hydraulics.energy(ch, v + q)
    d_u = u_after - u_before
    d_e = e_after - e_before
    raw = d_u + d_e
    work = max(ZERO, raw)
    dissipation = max(ZERO, -raw)

    frame = dict(
        to=to, d=d, z_before=z, z_after=to,
        x_before=x, x_after=x1, q=q, n=q, a=q, r=0,
        refill=max(0, x - x1), discarded=d - (x1 - x),
        v_before=v, v_after=v + q, room=room,
        cable_before=cable_before, cable_after=cable_after,
        oil_energy_before=e_before, oil_energy_after=e_after,
        dU=d_u, dE=d_e, work=work, dissipation=dissipation,
        relief=ZERO, margin_after=ch['L'] - x1, reason='ACCEPTED')
    require(work + u_before + e_before == u_after + e_after + dissipation,
            'trim energy balance')
    require(0 <= x1 <= ch['L'] and 0 <= v + q <= ch['M'] and q == max(0, x1 - x),
            'trim stroke bounds')
    return frame


def _trial(cf, ch, z, x, v, to, cylinder):
    """Non-raising settle for route search; ``None`` marks an impossible step."""
    try:
        return settle_move(cf, ch, z, x, v, to, cylinder)
    except Rejection:
        return None


# ---------------------------------------------------------------------------
# Route search and stable recommendation
# ---------------------------------------------------------------------------

def enumerate_routes(cf, ch, state, stops, target, min_margin, moves_left, budget_left,
                     cylinder):
    """All feasible completion routes from ``state=(z,x,v)``.

    A route is a sequence of allowed docking heights whose final stop is the
    target and whose final remaining stroke ``L - x`` is at least
    ``min_margin``.  Every step must be physically admissible and the sum of
    its minimum winch works must fit ``budget_left``.  The empty route is
    returned when the current state already satisfies the handover.
    """
    z0, x0, v0 = state
    routes = []

    def is_goal(z, x):
        return z == target and ch['L'] - x >= min_margin

    if is_goal(z0, x0):
        routes.append(dict(sequence=[], moves=0, work=ZERO,
                           dissipation=ZERO, margin=ch['L'] - x0,
                           end=dict(z=z0, x=x0, v=v0), steps=[]))

    def dfs(z, x, v, depth, spent_work, spent_diss, sequence, steps):
        if depth >= moves_left:
            return
        for to in stops:
            frame = _trial(cf, ch, z, x, v, to, cylinder)
            if frame is None:
                continue
            work = frame['work']
            if spent_work + work > budget_left:
                continue
            nz, nx, nv = frame['z_after'], frame['x_after'], frame['v_after']
            next_sequence = sequence + [to]
            next_steps = steps + [_step_summary(frame)]
            next_work = spent_work + work
            next_diss = spent_diss + frame['dissipation']
            if is_goal(nz, nx):
                routes.append(dict(
                    sequence=next_sequence, moves=len(next_sequence), work=next_work,
                    dissipation=next_diss, margin=ch['L'] - nx,
                    end=dict(z=nz, x=nx, v=nv), steps=next_steps))
            dfs(nz, nx, nv, depth + 1, next_work, next_diss,
                next_sequence, next_steps)

    dfs(z0, x0, v0, 0, ZERO, ZERO, [], [])
    routes.sort(key=lambda r: (r['work'], r['moves'], tuple(r['sequence'])))
    return routes


def recommend(routes):
    return routes[0] if routes else None


def build_plan(scene, order_row, definition, move_rows):
    c = scene.config()
    cf, ch = c['float'], c['hydraulic']
    body = scene.state('floats')
    cylinder = scene.state('cylinders')
    tank = scene.state('accumulators')
    usage = _usage(move_rows)
    moves_left = definition['max_moves'] - usage['moves']
    budget_left = definition['budget'] - usage['work']
    if moves_left < 0 or budget_left < 0:
        # Defensive: accepted moves are gated, so this cannot occur.
        routes = []
    else:
        routes = enumerate_routes(
            cf, ch, (body['z'], cylinder['x'], tank['v']),
            definition['stops'], definition['target'], definition['min_margin'],
            moves_left, budget_left, cylinder)
    pick = recommend(routes)
    recommendation = None
    if pick is not None:
        recommendation = _route_view(pick, usage, definition)
    return dict(basis=BASIS_MIN_WORK, feasible=pick is not None,
                recommendation=recommendation,
                routes=[_route_view(r, usage, definition) for r in routes],
                used_moves=usage['moves'], used_work=usage['work'],
                used_dissipation=usage['dissipation'],
                moves_left=max(0, moves_left),
                budget_left=max(ZERO, budget_left),
                required_margin=definition['min_margin'])


def _route_view(route, usage, definition):
    return dict(
        sequence=list(route['sequence']),
        moves=route['moves'],
        work=route['work'],
        dissipation=route['dissipation'],
        margin=route['margin'],
        end=dict(route['end']),
        steps=route['steps'],
        total_moves=usage['moves'] + route['moves'],
        total_work=usage['work'] + route['work'],
        total_dissipation=usage['dissipation'] + route['dissipation'],
        required_margin=definition['min_margin'])


# ---------------------------------------------------------------------------
# Persisted projection (query surface)
# ---------------------------------------------------------------------------

def view(db, name):
    scene = Scene(db, name)
    if not scene.row:
        return None
    row = _order_row(db, name)
    if row is None:
        return None
    definition = _definition(row)
    move_rows = _move_rows(db, name, row['order_id'])
    usage = _usage(move_rows)
    c = scene.config()
    _, cylinder, tank, current = _current(scene, c['hydraulic'])
    moves = [json.loads(r['payload']) for r in move_rows]
    projection = dict(
        order_id=row['order_id'], status=row['status'],
        opened_version=row['opened_version'], closed_version=row['closed_version'],
        opened_tick=row['opened_tick'], definition=_definition_jsonable(definition),
        usage=dict(moves=usage['moves'], work=usage['work'],
                   dissipation=usage['dissipation'],
                   max_moves=definition['max_moves'],
                   budget=definition['budget'],
                   moves_left=definition['max_moves'] - usage['moves'],
                   budget_left=definition['budget'] - usage['work']),
        current=current, moves=moves, handover=None, plan=None)
    if row['handover'] is not None:
        projection['handover'] = json.loads(row['handover'])
    if row['status'] == 'ACTIVE':
        projection['plan'] = build_plan(scene, row, definition, move_rows)
    return projection


def _definition_jsonable(definition):
    return dict(target=definition['target'], stops=list(definition['stops']),
                max_moves=definition['max_moves'], budget=definition['budget'],
                min_margin=definition['min_margin'])


def query(db, data):
    """Read-only query entry used by the CLI/service wrapper."""
    name = data['scene_id'] if isinstance(data, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise Rejection('INVALID_ID', field='scene_id')
    projection = view(db, name)
    if projection is None:
        raise Rejection('TRIM_ORDER_NOT_FOUND', scene_id=name)
    return dict(ok=True, scene_id=name, **projection)


# ---------------------------------------------------------------------------
# Write commands (invoked from service.execute inside the transaction)
# ---------------------------------------------------------------------------

def _require_joint_assets(scene):
    config = scene.config()
    if 'float' not in config or 'hydraulic' not in config:
        raise Rejection('ASSET_NOT_FOUND', asset='trim')
    return config


def open_order(scene, data):
    fields(data, *OPEN_FIELDS)
    config = _require_joint_assets(scene)
    cf, ch = config['float'], config['hydraulic']
    body = scene.state('floats')
    if body is None:
        raise Rejection('SCENE_NOT_FOUND')
    if body['mode'] != 'PARKED':
        raise Rejection('TRIM_NOT_PARKED', mode=body['mode'],
                        generation=body['generation'])
    existing = _order_row(scene.db, scene.name, active_only=True)
    if existing is not None:
        raise Rejection('TRIM_ORDER_EXISTS', order_id=existing['order_id'])

    target = integer(data, 'target', -cf['Z'], cf['Z'])
    raw_stops = data['stops']
    if not isinstance(raw_stops, list) or not 1 <= len(raw_stops) <= MAX_STOPS:
        raise Rejection('OUT_OF_RANGE', field='stops', minimum=1, maximum=MAX_STOPS)
    stops = []
    for index, raw in enumerate(raw_stops):
        if type(raw) is not int:
            raise Rejection('INVALID_INTEGER', field=f'stops[{index}]')
        if not -cf['Z'] <= raw <= cf['Z']:
            raise Rejection('OUT_OF_RANGE', field=f'stops[{index}]',
                            minimum=-cf['Z'], maximum=cf['Z'])
        if raw not in stops:
            stops.append(raw)
    if target not in stops:
        raise Rejection('TRIM_STOPS_MUST_INCLUDE_TARGET', target=target, stops=stops)
    max_moves = integer(data, 'max_moves', 1, MAX_MOVES)
    budget = number(data, 'budget', low=0, high=10**9)
    min_margin = integer(data, 'min_margin', 0, ch['L'])

    count = scene.db.execute('SELECT COUNT(*) AS n FROM trim_orders WHERE scene_id=?',
                             (scene.name,)).fetchone()['n']
    order_id = f'trim-{count + 1}'
    definition = dict(target=target, stops=stops, max_moves=max_moves,
                      budget=budget, min_margin=min_margin)
    version = scene.row['version'] + 1
    scene.db.execute(
        '''INSERT INTO trim_orders(scene_id,order_id,version,opened_tick,status,
                                    definition,opened_version)
           VALUES (?,?,?,?, 'ACTIVE', ?, ?)''',
        (scene.name, order_id, version, scene.row['tick'],
         dump(definition), version))
    row = _order_row(scene.db, scene.name)
    move_rows = []
    plan = build_plan(scene, row, definition, move_rows)
    return dict(action='trim-open', order_id=order_id, status='ACTIVE',
                definition=_definition_jsonable(definition),
                usage=dict(moves=0, work=ZERO, dissipation=ZERO,
                           max_moves=max_moves, budget=budget,
                           moves_left=max_moves, budget_left=budget),
                current=_current(scene, ch)[3], plan=plan)


def apply_move(scene, data):
    fields(data, *MOVE_FIELDS)
    config = _require_joint_assets(scene)
    cf, ch = config['float'], config['hydraulic']
    order = _order_row(scene.db, scene.name, active_only=True)
    if order is None:
        raise Rejection('TRIM_NO_ACTIVE_ORDER')
    definition = _definition(order)
    to = integer(data, 'to', -cf['Z'], cf['Z'])
    if to not in definition['stops']:
        raise Rejection('TRIM_BAD_STOP', to=to, allowed=definition['stops'])

    move_rows = _move_rows(scene.db, scene.name, order['order_id'])
    used = _usage(move_rows)
    seq = used['moves'] + 1
    if used['moves'] >= definition['max_moves']:
        raise Rejection('TRIM_MOVES_EXHAUSTED', max_moves=definition['max_moves'])

    body = scene.state('floats')
    cylinder = scene.state('cylinders')
    tank = scene.state('accumulators')
    frame = settle_move(cf, ch, body['z'], cylinder['x'], tank['v'], to, cylinder)

    if used['work'] + frame['work'] > definition['budget']:
        raise Rejection('TRIM_BUDGET_EXCEEDED',
                        used=used['work'], step_work=frame['work'],
                        budget=definition['budget'],
                        remaining=definition['budget'] - used['work'])

    # Forward viability: after this very move a completion must still exist.
    post_cylinder = dict(cylinder, x=frame['x_after'])
    routes = enumerate_routes(
        cf, ch, (frame['z_after'], frame['x_after'], frame['v_after']),
        definition['stops'], definition['target'], definition['min_margin'],
        definition['max_moves'] - seq,
        definition['budget'] - used['work'] - frame['work'],
        post_cylinder)
    if not routes:
        raise Rejection('TRIM_NO_ROUTE', order_id=order['order_id'], to=to,
                        seq=seq, reason='MOVE_LEAVES_NO_COMPLETION',
                        z=frame['z_after'], x=frame['x_after'], v=frame['v_after'],
                        margin=ch['L'] - frame['x_after'])

    # A winch relocation invalidates the pre-trim calm certification: the
    # float must collect two fresh calm samples before resume is allowed.
    calm_before = body['calm']
    # Commit the one settled move and its physical state together.
    next_body = dict(body, z=frame['z_after'], calm=0)
    next_cylinder = dict(cylinder, x=frame['x_after'])
    next_tank = hydraulics.accumulator(ch, frame['v_after'])
    scene.save('floats', next_body)
    scene.save('moorings', frame['cable_after'])
    scene.save('cylinders', next_cylinder)
    scene.save('accumulators', next_tank)

    version = scene.row['version'] + 1
    scene.db.execute(
        '''INSERT INTO trim_moves(scene_id,order_id,seq,version,tick,request_id,
                                   to_height,payload)
           VALUES (?,?,?,?,?,?,?,?)''',
        (scene.name, order['order_id'], seq, version, scene.row['tick'],
         data['request_id'], to, dump(frame)))
    all_rows = _move_rows(scene.db, scene.name, order['order_id'])
    new_usage = _usage(all_rows)
    plan = build_plan(scene, order, definition, all_rows)
    return dict(action='trim-move', order_id=order['order_id'], seq=seq,
               tick=scene.row['tick'], move=frame,
               calm_before=calm_before, calm_after=0,
               usage=dict(moves=new_usage['moves'], work=new_usage['work'],
                          dissipation=new_usage['dissipation'],
                          max_moves=definition['max_moves'], budget=definition['budget'],
                          moves_left=definition['max_moves'] - new_usage['moves'],
                          budget_left=definition['budget'] - new_usage['work']),
               current=_current(scene, ch)[3], plan=plan)


def close_order(scene, data):
    fields(data, *CLOSE_FIELDS)
    config = _require_joint_assets(scene)
    ch = config['hydraulic']
    order = _order_row(scene.db, scene.name, active_only=True)
    if order is None:
        raise Rejection('TRIM_NO_ACTIVE_ORDER')
    definition = _definition(order)
    body = scene.state('floats')
    cylinder = scene.state('cylinders')
    tank = scene.state('accumulators')
    margin = ch['L'] - cylinder['x']
    if body['z'] != definition['target']:
        raise Rejection('TRIM_HANDOVER_NOT_MET', reason='TARGET_NOT_REACHED',
                        z=body['z'], target=definition['target'])
    if margin < definition['min_margin']:
        raise Rejection('TRIM_HANDOVER_NOT_MET', reason='MARGIN_TOO_SMALL',
                        margin=margin, required=definition['min_margin'], x=cylinder['x'])
    move_rows = _move_rows(scene.db, scene.name, order['order_id'])
    usage = _usage(move_rows)
    handover = dict(
        order_id=order['order_id'], status='CLOSED',
        target=definition['target'], z=body['z'], x=cylinder['x'], v=tank['v'],
        margin=margin, min_margin=definition['min_margin'],
        moves_used=usage['moves'], max_moves=definition['max_moves'],
        work_used=usage['work'], budget=definition['budget'],
        dissipation_total=usage['dissipation'],
        request_id=data['request_id'])
    version = scene.row['version'] + 1
    scene.db.execute(
        "UPDATE trim_orders SET status='CLOSED', closed_version=?, handover=? "
        'WHERE scene_id=? AND order_id=?',
        (version, dump(handover), scene.name, order['order_id']))
    return dict(action='trim-close', order_id=order['order_id'], status='CLOSED',
                handover=handover,
                usage=dict(moves=usage['moves'], work=usage['work'],
                           dissipation=usage['dissipation']))
