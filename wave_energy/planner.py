"""Read-only trial-close planning against a bounded forecast."""
from . import electrical, heave
from .values import Rejection, fields, integer

MAX_STEPS = 6
BASE = ('scene_id', 'request_id', 'expected_version')

# Preference for choosing between feasible schedules.  Both orderings recover
# the whole bus on the handover deadline; ``critical_first`` gets the critical
# group energized as early as possible, ``bus_first`` gets both groups energized
# as early as possible.
PREFERENCES = ('critical_first', 'bus_first')


def normalize(preference):
    aliases = {'critical-first': 'critical_first', 'critical_first': 'critical_first',
               'bus-first': 'bus_first', 'bus_first': 'bus_first'}
    if preference not in aliases:
        raise Rejection('INVALID_PREFERENCE', preference=preference)
    return aliases[preference]


def parse_forecast(forecast):
    if not isinstance(forecast, list) or not 1 <= len(forecast) <= MAX_STEPS:
        raise Rejection('INVALID_FORECAST')
    samples = []
    for row in forecast:
        fields(row, 'h', 'F', 'g')
        samples.append(dict(h=integer(row, 'h', -1000, 1000),
                            F=integer(row, 'F', -10**6, 10**6),
                            g=integer(row, 'g', 0, 1000)))
    return samples


def run_trial(c, bus_c, bus, cylinder, tank, critical, ordinary, d, A, g, action, parked=False):
    """Replay one joint tick with a trial action through the real settlement."""
    trial = None if action == 'wait' else action
    end_cylinder, end_tank, pump, gen = electrical.step_chain(
        c, cylinder, tank, d, A, dict(g=g, g_trial=trial), parked=parked)
    end_bus, loads, delivery = electrical.step(bus_c, bus, critical, ordinary, gen['G'], trial)
    return end_cylinder, end_tank, end_bus, loads['critical'], loads['ordinary'], pump, gen, delivery


def is_goal(critical, ordinary):
    return critical['mode'] == 'ON' and ordinary['mode'] == 'ON'


def plan(scene, data, tick_input):
    """Answer whether the deadline tick can bring both groups up, and how."""
    fields(data, *BASE, 'forecast', optional=('preference', 'horizon'))
    scene_data = scene.config()
    for kind in ('float', 'hydraulic', 'bus'):
        if kind not in scene_data:
            raise Rejection('ASSET_NOT_FOUND', asset=kind)
    forecast = parse_forecast(data['forecast'])
    preference = normalize(data.get('preference', 'critical_first'))
    horizon = integer(data, 'horizon', 1, MAX_STEPS) if 'horizon' in data else len(forecast)
    if horizon > len(forecast):
        raise Rejection('INVALID_HORIZON', horizon=horizon, samples=len(forecast))
    forecast = forecast[:horizon]
    state = (scene_data, scene.state('cylinders'), scene.state('accumulators'),
             scene.state('buses'), scene.state('critical_loads'),
             scene.state('ordinary_loads'), scene.state('floats'),
             scene.state('moorings'), tick_input)
    schedules, attempts = explore(state, forecast, horizon)
    feasible = [item for item in schedules if is_goal(item['critical'], item['ordinary'])]
    result = dict(ok=True, scene_id=scene.name, as_of_tick=tick_input, horizon=horizon,
                  deadline_tick=tick_input + horizon - 1, preference=preference,
                  feasible=bool(feasible), forecast=forecast, attempts=attempts)
    if not feasible:
        result.update(valid=False, trial_tick=None, trial_action='wait',
                      plan=[], recovered=[], final=None, samples=[])
        return result
    chosen = min(feasible, key=lambda item: schedule_key(item, preference))
    result.update(valid=True, trial_tick=first_trial_tick(chosen),
                  trial_action=first_trial_action(chosen),
                  plan=chosen['records'], samples=chosen['records'],
                  recovered=chosen['recovered'], final=snapshot(chosen['state']))
    return result


def first_trial_tick(schedule):
    return next(record['tick'] for record in schedule['records'] if record['action'] != 'wait')


def first_trial_action(schedule):
    return next(record['action'] for record in schedule['records'] if record['action'] != 'wait')


def schedule_key(schedule, preference):
    """Order feasible schedules by the chosen handover preference.

    ``critical_first`` takes the earliest tick at which critical is energized
    (then the whole bus); ``bus_first`` takes the earliest tick at which both
    groups are energized.  The deadline always stays fixed at the forecast
    horizon, so the schedule list is not padded to reach it.
    """
    def recovery(name):
        return next((record['tick'] for record in schedule['records']
                     if name in record['picked_up']), schedule['deadline'] + 7)

    critical = recovery('critical')
    ordinary = recovery('ordinary')
    first = critical if preference == 'critical_first' else ordinary
    return (first, critical, ordinary)

def explore(state, forecast, horizon):
    schedules = []
    attempts = []

    def depth(position, current, records, recovered):
        (c, cylinder, tank, bus, critical, ordinary, body, cable, tick) = current
        if position == horizon:
            if is_goal(critical, ordinary) and len(recovered) == 2:
                schedules.append(dict(records=list(records), recovered=list(recovered),
                                      critical=critical, ordinary=ordinary, state=current,
                                      deadline=position))
            return
        sample = forecast[position]
        body, cable, frame = heave.step(c['float'], body, cable, sample, False)
        d, A = frame['d'], frame['A']
        parked = body['mode'] == 'PARKED'
        for action in electrical.ACTIONS:
            trial = None if action == 'wait' else action
            if trial is not None:
                try:
                    electrical.validate(bus, critical, ordinary, trial)
                except Rejection as error:
                    attempts.append(dict(tick=tick, action=action, ok=False,
                                         code=error.code, **error.details))
                    continue
            try:
                outcome = run_trial(c['hydraulic'], c['bus'], bus, cylinder, tank, critical,
                                    ordinary, d, A, sample['g'], action, parked)
            except Rejection as error:
                attempts.append(dict(tick=tick, action=action, ok=False,
                                     code=error.code, **error.details))
                continue
            (next_cylinder, next_tank, next_bus, next_critical, next_ordinary,
             pump, gen, delivery) = outcome
            if trial not in (None, 'wait'):
                wanted = set(electrical.closed_names(trial))
                if not wanted <= set(delivery['picked_up']):
                    # Only schedules whose every trial close succeeds are
                    # usable; a pickup that stays CUT is reported, not chosen.
                    attempts.append(dict(tick=tick, action=action, ok=False,
                                         code='INSUFFICIENT_ENERGY',
                                         picked_up=delivery['picked_up']))
                    continue
            record = dict(tick=tick, action=action, g=sample['g'], G=gen['G'],
                          attempted=delivery['attempted'],
                          picked_up=delivery['picked_up'],
                          critical=next_critical['mode'], ordinary=next_ordinary['mode'],
                          bus_after=next_bus['S'], oil_after=next_tank['v'])
            records.append(record)
            grown = recovered + list(delivery['picked_up'])
            depth(position + 1, (c, next_cylinder, next_tank, next_bus, next_critical,
                                 next_ordinary, body, cable, tick + 1),
                  records, grown)
            records.pop()

    depth(0, state, [], [])
    return schedules, attempts


def snapshot(state):
    _, cylinder, tank, bus, critical, ordinary, _, _, tick = state
    return dict(tick=tick, cylinder=cylinder['x'], oil=tank['v'], bus=bus['S'],
                critical=critical['mode'], ordinary=ordinary['mode'])
