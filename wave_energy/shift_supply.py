"""Shift supply guarantee sheet (班次保供单).

A signed sheet binds one joint scene to a short horizon (1..6 beats from the
current tick), at most four complete candidate sample sequences and at most
six named work tickets.  The sheet is an *executable* causal policy tree:

* the guaranteed count is the largest number of tickets that can be completed
  on **every** candidate sequence while every beat's critical load is fully
  supplied (``max min_s completed``);
* the action for beat ``t`` (one named ticket or IDLE) may only depend on the
  reports already admitted before beat ``t``; sequences sharing the prefix
  through ``t-1`` therefore share one decision;
* among policies reaching the same guaranteed count a single stable
  preference is applied: completions are pushed to the earliest possible beat
  (lexicographic maximisation of per-beat completion totals over all
  sequences), with deterministic canonical tie-breaking.

Every candidate path is settled with the production
:mod:`wave_energy.hydraulics` and :mod:`wave_energy.electrical` code, so the
oil remaining in the accumulator, cylinder lock state and bus balance all
influence which ticket can actually be finished.

Signing consumes no oil, no electricity and no beat.  The sheet is persisted
as accepted facts (the ``shift sign`` command); ``joint step`` consults it,
validates the incoming report against the still-possible sequences and books
the pre-decided action together with the real supply.  ``audit`` replays the
same facts and therefore rebuilds the sheet and every per-beat completion.
"""
import json

from . import electrical, heave, hydraulics
from .values import Rejection, dump, exact, identity, integer

PREFERENCE_EARLY = 'EARLY'
PREFERENCE_ALIASES = {
    'EARLY': PREFERENCE_EARLY,
    'EARLY_COMPLETION': PREFERENCE_EARLY,
    'EARLIEST': PREFERENCE_EARLY,
    'ASAP': PREFERENCE_EARLY,
}

IDLE_ACTION = {'kind': 'IDLE'}

MAX_HORIZON = 6
MAX_SEQUENCES = 4
MAX_TICKETS = 6

# Input ranges mirror the joint step validation in simulation.py.
SAMPLE_RANGES = {'h': (-1000, 1000), 'F': (-10**6, 10**6), 'g': (0, 1000)}


# ---------------------------------------------------------------------------
# Payload normalization
# ---------------------------------------------------------------------------

def _sample_triple(raw, where):
    """Return a canonical ``[h, F, g]`` triple from an object or a list."""
    if isinstance(raw, dict):
        if set(raw) != {'h', 'F', 'g'}:
            raise Rejection('INVALID_FIELDS', field=where, extra=sorted(set(raw) - {'h', 'F', 'g'}),
                            missing=sorted({'h', 'F', 'g'} - set(raw)))
        values = [raw['h'], raw['F'], raw['g']]
    elif isinstance(raw, (list, tuple)) and len(raw) == 3:
        values = list(raw)
    else:
        raise Rejection('INVALID_OBJECT', field=where)
    triple = []
    for key, value in zip(('h', 'F', 'g'), values):
        low, high = SAMPLE_RANGES[key]
        if type(value) is not int or not low <= value <= high:
            raise Rejection('INVALID_INTEGER', field=f'{where}.{key}', minimum=low, maximum=high)
        triple.append(value)
    return triple


def normalize_definition(data, start_tick):
    """Validate and canonicalize a signed sheet payload.

    Returns ``(definition, preference)`` where definition is JSON-safe and
    every sequence sample is a ``[h, F, g]`` list.
    """
    allowed = {'scene_id', 'request_id', 'expected_version', 'sheet_id',
               'horizon', 'sequences', 'tickets', 'preference'}
    extra = sorted(set(data) - allowed)
    if extra:
        raise Rejection('INVALID_FIELDS', extra=extra)

    raw_sequences = data.get('sequences')
    if not isinstance(raw_sequences, list) or not 1 <= len(raw_sequences) <= MAX_SEQUENCES:
        raise Rejection('OUT_OF_RANGE', field='sequences', minimum=1, maximum=MAX_SEQUENCES)

    sequences = []
    seen_ids = set()
    common_length = None
    for index, raw_seq in enumerate(raw_sequences):
        where = f'sequences[{index}]'
        if isinstance(raw_seq, dict):
            seq_id = raw_seq.get('sequence_id') or f'SEQ-{index + 1}'
            raw_samples = raw_seq.get('samples')
            seq_extra = sorted(set(raw_seq) - {'sequence_id', 'samples'})
            if seq_extra:
                raise Rejection('INVALID_FIELDS', field=where, extra=seq_extra)
        else:
            seq_id, raw_samples = f'SEQ-{index + 1}', raw_seq
        seq_id = identity({'sequence_id': seq_id}, 'sequence_id')
        if seq_id in seen_ids:
            raise Rejection('INVALID_FIELDS', field=f'{where}.sequence_id', duplicate=seq_id)
        seen_ids.add(seq_id)
        if not isinstance(raw_samples, list) or not 1 <= len(raw_samples) <= MAX_HORIZON:
            raise Rejection('OUT_OF_RANGE', field=f'{where}.samples', minimum=1, maximum=MAX_HORIZON)
        samples = [_sample_triple(sample, f'{where}.samples[{j}]')
                   for j, sample in enumerate(raw_samples)]
        if common_length is None:
            common_length = len(samples)
        elif len(samples) != common_length:
            raise Rejection('INVALID_FIELDS', field='sequences',
                            detail='all candidate sequences must have the same length')
        sequences.append({'sequence_id': seq_id, 'samples': samples})

    horizon = data.get('horizon', common_length)
    horizon = integer({'horizon': horizon}, 'horizon', 1, MAX_HORIZON)
    if horizon != common_length:
        raise Rejection('OUT_OF_RANGE', field='horizon', expected=common_length)

    raw_tickets = data.get('tickets', [])
    if not isinstance(raw_tickets, list) or len(raw_tickets) > MAX_TICKETS:
        raise Rejection('OUT_OF_RANGE', field='tickets', minimum=0, maximum=MAX_TICKETS)
    tickets = []
    seen_tickets = set()
    for index, raw_ticket in enumerate(raw_tickets):
        where = f'tickets[{index}]'
        if not isinstance(raw_ticket, dict):
            raise Rejection('INVALID_OBJECT', field=where)
        ticket_extra = sorted(set(raw_ticket) - {'ticket_id', 'first_tick', 'last_tick', 'first', 'last'})
        if ticket_extra:
            raise Rejection('INVALID_FIELDS', field=where, extra=ticket_extra)
        ticket_id = identity(raw_ticket, 'ticket_id')
        if ticket_id in seen_tickets:
            raise Rejection('INVALID_FIELDS', field=f'{where}.ticket_id', duplicate=ticket_id)
        seen_tickets.add(ticket_id)
        first = raw_ticket.get('first_tick', raw_ticket.get('first'))
        last = raw_ticket.get('last_tick', raw_ticket.get('last'))
        first = integer({'first': first}, 'first', 0, 9999)
        last = integer({'last': last}, 'last', 0, 9999)
        if first > last:
            raise Rejection('INVALID_FIELDS', field=f'{where}.first_tick', detail='first after last')
        if first < start_tick or last > start_tick + horizon - 1:
            raise Rejection('OUT_OF_RANGE', field=f'{where}.first_tick',
                            covered=[start_tick, start_tick + horizon - 1])
        tickets.append({'ticket_id': ticket_id, 'first_tick': first, 'last_tick': last})

    preference = data.get('preference', PREFERENCE_EARLY)
    if not isinstance(preference, str) or preference.upper() not in PREFERENCE_ALIASES:
        raise Rejection('INVALID_FIELDS', field='preference',
                        allowed=sorted(set(PREFERENCE_ALIASES.values())))
    preference = PREFERENCE_ALIASES[preference.upper()]

    sheet_id = data.get('sheet_id') or f"sheet-{data['request_id']}"
    sheet_id = identity({'sheet_id': sheet_id}, 'sheet_id')
    definition = {'sheet_id': sheet_id, 'start_tick': start_tick, 'horizon': horizon,
                  'preference': preference, 'sequences': sequences, 'tickets': tickets}
    return definition, preference


def prefix_key(prefix):
    """Canonical map key for an admitted prefix (list of ``[h,F,g]``)."""
    return dump(prefix)


def sample_key(sample):
    return dump(list(sample))


# ---------------------------------------------------------------------------
# Exact path simulation through the production physical modules
# ---------------------------------------------------------------------------

def initial_state(scene):
    return {
        'body': scene.state('floats'),
        'cable': scene.state('moorings'),
        'cylinder': scene.state('cylinders'),
        'tank': scene.state('accumulators'),
        'bus': scene.state('buses'),
        'critical': scene.state('critical_loads'),
        'ordinary': scene.state('ordinary_loads'),
    }


def simulate_tick(config, state, sample, action):
    """Advance one joint beat along one candidate path.

    Mirrors the joint branch of :func:`wave_energy.simulation.step` but keeps
    all state in memory (exact ``Fraction`` arithmetic).  Returns the new state
    bundle and a small outcome record.
    """
    h, force, g = sample
    data = {'h': h, 'F': force, 'g': g}
    body, cable, frame = heave.step(config['float'], state['body'], state['cable'], data, False)
    parked = body['mode'] == 'PARKED'
    cylinder, tank, pump, generation = hydraulics.step(
        config['hydraulic'], state['cylinder'], state['tank'],
        frame['d'], frame['A'], data, parked)
    idle = action['kind'] == 'IDLE'
    bus, load_states, delivery = electrical.step(
        config['bus'], state['bus'], state['critical'], state['ordinary'],
        generation['G'], 'IDLE' if idle else 'AUTO')
    new_state = {'body': body, 'cable': cable, 'cylinder': cylinder, 'tank': tank,
                 'bus': bus, 'critical': load_states['critical'],
                 'ordinary': load_states['ordinary']}
    critical_row = delivery['loads']['critical']
    ordinary_row = delivery['loads']['ordinary']
    critical_ok = critical_row['reason'] == 'SUPPLIED'
    ordinary_full = ordinary_row['reason'] == 'SUPPLIED' and \
        ordinary_row['served'] == exact(state['ordinary']['P'])
    return new_state, {
        'frame': frame, 'pump': pump, 'generation': generation, 'delivery': delivery,
        'critical_ok': critical_ok, 'ordinary_full': ordinary_full,
        'ordinary_reason': ordinary_row['reason'],
        'ordinary_served': ordinary_row['served'],
    }


# ---------------------------------------------------------------------------
# Causal policy optimization
# ---------------------------------------------------------------------------

def build_trie(sequences):
    """Prefix trie of the candidate sequences.

    Each node is a dict with ``depth`` (beats already decided), ``prefix`` (the
    reports admitted before the decision at this node), ``children`` keyed by
    the next sample key and ``members`` (sequence indices sharing the prefix).
    """
    root = {'depth': 0, 'prefix': [], 'children': {}, 'members': list(range(len(sequences)))}
    nodes = [root]

    def add(node, depth, index):
        if depth == len(sequences[index]['samples']):
            return
        sample = sequences[index]['samples'][depth]
        key = sample_key(sample)
        child = node['children'].get(key)
        if child is None:
            child = {'depth': depth + 1, 'prefix': node['prefix'] + [list(sample)],
                     'children': {}, 'members': []}
            node['children'][key] = child
            nodes.append(child)
        child['members'].append(index)
        add(child, depth + 1, index)

    for index, sequence in enumerate(sequences):
        add(root, 0, index)
    return root, nodes


def _action_list(definition, node, done):
    """Actions legal at a trie node, in stable canonical tie-break order."""
    beat = definition['start_tick'] + node['depth']
    actions = [IDLE_ACTION]
    eligible = [ticket for ticket in definition['tickets']
                if ticket['ticket_id'] not in done
                and ticket['first_tick'] <= beat <= ticket['last_tick']]
    for ticket in sorted(eligible, key=lambda item: item['ticket_id']):
        actions.append({'kind': 'TICKET', 'ticket_id': ticket['ticket_id']})
    return actions


def optimize(config, state, definition):
    """Find the guaranteed count and the preference-optimal causal policy.

    Returns ``{'guaranteed': G, 'policy': [{'prefix','key','tick','action'}]}``.
    Raises ``Rejection('SHIFT_PLAN_INFEASIBLE')`` if no policy can hold every
    critical load for every candidate sequence.
    """
    horizon = definition['horizon']
    sequences = definition['sequences']
    ticket_count = len(definition['tickets'])
    root, _nodes = build_trie(sequences)
    base = len(sequences) + 1  # preference digit base; per-beat totals <= K

    memo = {}

    def state_key(bundle):
        return dump(bundle)

    def dp(node, bundle, done, need):
        """Best encoded preference value for this subtree.

        ``need`` is the number of further completions every leaf under this
        node must still achieve.  Returns ``(value, choice)`` with
        ``choice = (action, [(child, child_choice, completed_flag), ...])``;
        ``value is None`` means the guarantee is infeasible.  At a leaf the
        choice is ``None``.
        """
        if node['depth'] == horizon:
            return (0, None) if need <= 0 else (None, None)
        key = (prefix_key(node['prefix']), state_key(bundle),
               tuple(sorted(done)), need)
        if key in memo:
            return memo[key]

        weight = base ** (horizon - 1 - node['depth'])
        best_value = None
        best_choice = None
        for action in _action_list(definition, node, frozenset(done)):
            kids = []
            value = 0
            feasible = True
            for child in node['children'].values():
                sample = child['prefix'][-1]
                try:
                    next_bundle, outcome = simulate_tick(config, bundle, sample, action)
                except Rejection:
                    feasible = False
                    break
                if not outcome['critical_ok']:
                    feasible = False
                    break
                completed = 1 if action['kind'] == 'TICKET' and outcome['ordinary_full'] else 0
                next_done = frozenset(done | ({action['ticket_id']} if completed else frozenset()))
                child_value, child_choice = dp(child, next_bundle, next_done, need - completed)
                if child_value is None:
                    feasible = False
                    break
                value += completed * len(child['members']) * weight + child_value
                kids.append((child, child_choice, completed))
            if feasible and (best_value is None or value > best_value):
                # Actions are enumerated IDLE-first and we only replace on a
                # strictly larger value, so exact ties keep the canonical
                # (IDLE-preferring, ticket-id-sorted) choice.
                best_value, best_choice = value, (action, kids)
        result = (best_value, best_choice)
        memo[key] = result
        return result

    guaranteed = None
    root_choice = None
    upper = min(horizon, ticket_count)
    for target in range(upper, -1, -1):
        value, choice = dp(root, state, frozenset(), target)
        if value is not None:
            guaranteed, root_choice = target, choice
            break
    if root_choice is None:
        raise Rejection('SHIFT_PLAN_INFEASIBLE', horizon=horizon,
                        sequences=len(sequences))

    policy = []

    def walk(node, choice):
        action, kids = choice
        policy.append({'prefix': [list(sample) for sample in node['prefix']],
                       'key': prefix_key(node['prefix']),
                       'tick': definition['start_tick'] + node['depth'],
                       'action': action})
        for child, child_choice, _completed in kids:
            if child_choice is not None:
                walk(child, child_choice)

    walk(root, root_choice)
    policy.sort(key=lambda item: (len(item['prefix']), item['key']))
    actions = {item['key']: item['action'] for item in policy}
    return {'guaranteed': guaranteed, 'preference': definition['preference'],
            'policy': policy, 'actions': actions}


# ---------------------------------------------------------------------------
# Service handler (invoked by service.execute for the shift sign command)
# ---------------------------------------------------------------------------

def sign(scene, data):
    """Validate, optimize and persist a new sheet for ``scene``."""
    if scene.row is None:
        raise Rejection('SCENE_NOT_FOUND')
    if scene.row['mode'] != 'joint':
        raise Rejection('WRONG_STEP_OWNER', owner=scene.row['mode'])
    existing = scene.db.execute('SELECT sheet_id FROM shift_sheets WHERE scene_id=?',
                                (scene.name,)).fetchone()
    if existing is not None:
        raise Rejection('SHIFT_SHEET_EXISTS', sheet_id=existing['sheet_id'])

    start_tick = scene.row['tick']
    definition, preference = normalize_definition(data, start_tick)

    critical = scene.state('critical_loads')
    ordinary = scene.state('ordinary_loads')
    if critical is None or ordinary is None or \
            critical.get('mode') != 'ON' or ordinary.get('mode') != 'ON':
        raise Rejection('SHIFT_LOADS_NOT_ON',
                        critical=critical and critical.get('mode'),
                        ordinary=ordinary and ordinary.get('mode'))

    config = scene.config()
    for segment in ('float', 'hydraulic', 'bus'):
        if segment not in config:
            raise Rejection('INVALID_OBJECT', field=f'config.{segment}')
    state = initial_state(scene)
    plan = optimize(config, state, definition)

    version = scene.row['version'] + 1
    scene.db.execute('''INSERT INTO shift_sheets
                        (scene_id, sheet_id, version, start_tick, horizon,
                         guaranteed, preference, definition, plan, status)
                        VALUES (?,?,?,?,?,?,?,?,?,?)''',
                     (scene.name, definition['sheet_id'], version, start_tick,
                      definition['horizon'], plan['guaranteed'], preference,
                      dump(definition), dump(plan), 'ACTIVE'))
    root_decision = plan['actions'][prefix_key([])]
    return {
        'sheet_id': definition['sheet_id'],
        'start_tick': start_tick,
        'horizon': definition['horizon'],
        'guaranteed': plan['guaranteed'],
        'preference': preference,
        'sequences': [{'sequence_id': s['sequence_id'],
                       'samples': [{'h': h, 'F': f, 'g': g} for h, f, g in s['samples']]}
                      for s in definition['sequences']],
        'tickets': definition['tickets'],
        'status': 'ACTIVE',
        'next_decision': {'tick': start_tick, 'prefix': [],
                          'based_on_prefix': [], 'action': root_decision},
        'policy': [{'tick': item['tick'],
                    'prefix': [{'h': h, 'F': f, 'g': g} for h, f, g in item['prefix']],
                    'action': item['action']} for item in plan['policy']],
    }


# ---------------------------------------------------------------------------
# Joint step hook: admission check + pre-decided action
# ---------------------------------------------------------------------------

def load_sheet(db, name):
    row = db.execute('SELECT * FROM shift_sheets WHERE scene_id=?', (name,)).fetchone()
    if row is None:
        return None
    sheet = dict(row)
    sheet['definition_json'] = json.loads(row['definition'])
    sheet['plan_json'] = json.loads(row['plan'])
    return sheet


def _admitted_prefix(scene, start_tick, tick):
    rows = scene.db.execute(
        '''SELECT payload FROM samples WHERE scene_id=? AND tick>=? AND tick<?
           ORDER BY tick''', (scene.name, start_tick, tick)).fetchall()
    prefix = []
    for row in rows:
        raw = json.loads(row['payload'])
        prefix.append([raw['h'], raw['F'], raw['g']])
    return prefix


def prepare(scene, data):
    """Return the shift context for a joint step, or ``None`` for ordinary play.

    Validates that the incoming report is the next sample of at least one
    candidate sequence still compatible with the admitted prefix and resolves
    the pre-decided action for this beat.  Raises ``Rejection`` on mismatch.
    """
    if scene.row is None or scene.row['mode'] != 'joint':
        return None
    sheet = load_sheet(scene.db, scene.name)
    if sheet is None or sheet['status'] != 'ACTIVE':
        return None
    start_tick = sheet['start_tick']
    horizon = sheet['horizon']
    tick = data['tick']
    if tick < start_tick or tick >= start_tick + horizon:
        return None

    definition = sheet['definition_json']
    plan = sheet['plan_json']
    prefix = _admitted_prefix(scene, start_tick, tick)
    depth = tick - start_tick
    if len(prefix) != depth:
        # Tick sequencing is enforced by simulation.step; this is defensive.
        raise Rejection('SKIPPED_TICK', current=scene.row['tick'])
    key = prefix_key(prefix)
    action = plan['actions'].get(key)
    if action is None:  # pragma: no cover - reachable only via tampered state
        from .values import InvariantError
        raise InvariantError(f'missing shift policy node for prefix {key}')

    sample = [data['h'], data['F'], data['g']]
    matching = [s['sequence_id'] for s in definition['sequences']
                if s['samples'][:depth] == prefix and s['samples'][depth] == sample]
    if not matching:
        possible = [s['sequence_id'] for s in definition['sequences']
                    if s['samples'][:depth] == prefix]
        raise Rejection('SHIFT_SEQUENCE_MISMATCH', tick=tick, sample={'h': data['h'],
                        'F': data['F'], 'g': data['g']},
                        possible_sequences=possible, prefix=prefix)
    return {'sheet': sheet, 'definition': definition, 'plan': plan,
            'prefix': prefix, 'depth': depth, 'key': key, 'action': action,
            'sample': sample, 'matching': matching}


def settle(scene, ctx, data, entries):
    """Book the per-beat shift outcome after the physical ledgers are written.

    Returns the shift projection embedded in the joint step receipt.
    """
    sheet = ctx['sheet']
    tick = data['tick']
    ordinary_row = entries['supply']['ordinary']
    action = ctx['action']
    completed_ticket = None
    prior = scene.db.execute(
        'SELECT completed_ticket FROM shift_outcomes WHERE scene_id=? AND completed_ticket IS NOT NULL',
        (scene.name,)).fetchall()
    done_before = {row['completed_ticket'] for row in prior}
    if action['kind'] == 'TICKET' and action['ticket_id'] not in done_before \
            and ordinary_row['reason'] == 'SUPPLIED':
        completed_ticket = action['ticket_id']

    possible_after = [sid for sid in ctx['matching']]
    scene.db.execute('''INSERT INTO shift_outcomes
                        (scene_id, sheet_id, tick, prefix, action, sample, possible,
                         completed_ticket, ordinary_served, ordinary_reason)
                        VALUES (?,?,?,?,?,?,?,?,?,?)''',
                     (scene.name, sheet['sheet_id'], tick, dump(ctx['prefix']),
                      dump(action), dump(ctx['sample']), dump(possible_after),
                      completed_ticket, dump(ordinary_row['served']),
                      ordinary_row['reason']))
    if tick == sheet['start_tick'] + sheet['horizon'] - 1:
        scene.db.execute("UPDATE shift_sheets SET status='CLOSED' WHERE scene_id=? AND sheet_id=?",
                         (scene.name, sheet['sheet_id']))

    return {
        'sheet_id': sheet['sheet_id'],
        'tick': tick,
        'prefix': [{'h': h, 'F': f, 'g': g} for h, f, g in ctx['prefix']],
        'action': action,
        'sample': {'h': data['h'], 'F': data['F'], 'g': data['g']},
        'possible_sequences': possible_after,
        'completed_ticket': completed_ticket,
        'ordinary_served': ordinary_row['served'],
        'ordinary_reason': ordinary_row['reason'],
        'guaranteed': sheet['guaranteed'],
    }


# ---------------------------------------------------------------------------
# Query projection
# ---------------------------------------------------------------------------

def view(db, name):
    """Full shift-sheet projection for ``joint show`` / ``shift show``."""
    sheet = load_sheet(db, name)
    if sheet is None:
        return None
    definition = sheet['definition_json']
    plan = sheet['plan_json']
    rows = db.execute('''SELECT * FROM shift_outcomes WHERE scene_id=? ORDER BY tick''',
                      (name,)).fetchall()
    outcomes = []
    completed = {}
    prefix = []
    for row in rows:
        action = json.loads(row['action'])
        sample = json.loads(row['sample'])
        outcome = {
            'tick': row['tick'],
            'action': action,
            'sample': {'h': sample[0], 'F': sample[1], 'g': sample[2]},
            'possible_sequences': json.loads(row['possible']),
            'completed_ticket': row['completed_ticket'],
            'ordinary_served': json.loads(row['ordinary_served']),
            'ordinary_reason': row['ordinary_reason'],
        }
        outcomes.append(outcome)
        prefix.append(sample)
        if row['completed_ticket']:
            completed[row['completed_ticket']] = row['tick']

    scene_row = db.execute('SELECT tick FROM scenes WHERE scene_id=?', (name,)).fetchone()
    current_tick = scene_row['tick'] if scene_row else sheet['start_tick']
    horizon_end = sheet['start_tick'] + sheet['horizon']
    tickets = []
    for ticket in definition['tickets']:
        ticket_id = ticket['ticket_id']
        if ticket_id in completed:
            status = 'COMPLETED'
            completed_tick = completed[ticket_id]
        elif current_tick > ticket['last_tick']:
            status = 'EXPIRED'
            completed_tick = None
        else:
            status = 'PENDING'
            completed_tick = None
        tickets.append({**ticket, 'status': status, 'completed_tick': completed_tick})

    next_decision = None
    if current_tick < horizon_end and sheet['status'] == 'ACTIVE':
        action = plan['actions'].get(prefix_key(prefix))
        if action is not None:
            next_decision = {
                'tick': current_tick,
                'based_on_prefix': [{'h': h, 'F': f, 'g': g} for h, f, g in prefix],
                'action': action,
            }

    return {
        'sheet_id': sheet['sheet_id'],
        'status': sheet['status'],
        'start_tick': sheet['start_tick'],
        'horizon': sheet['horizon'],
        'covers': [sheet['start_tick'], horizon_end - 1],
        'guaranteed': sheet['guaranteed'],
        'preference': sheet['preference'],
        'sequences': [{'sequence_id': s['sequence_id'],
                       'samples': [{'h': h, 'F': f, 'g': g} for h, f, g in s['samples']]}
                      for s in definition['sequences']],
        'tickets': tickets,
        'completed_tickets': [ticket_id for ticket_id, _tick in sorted(
            completed.items(), key=lambda item: item[1])],
        'completed_count': len(completed),
        'prefix': [{'h': h, 'F': f, 'g': g} for h, f, g in prefix],
        'next_decision': next_decision,
        'outcomes': outcomes,
        'policy': plan['policy'],
    }


def sign_sheet(db, data):
    """Convenience entry point: sign through the transactional command path."""
    from .service import write
    return write(db, 'shift sign', data)


# Descriptive aliases for direct Python callers.
sign_shift_sheet = sign_sheet
get_shift_sheet = view


def build_plan(data, start_tick, config, state):
    """Normalize a raw sign payload and run the causal policy optimizer.

    Returns the normalized definition together with the guaranteed count and
    policy tree; does not persist anything.
    """
    definition, _preference = normalize_definition(data, start_tick)
    plan = optimize(config, state, definition)
    return {'definition': definition, **plan}
