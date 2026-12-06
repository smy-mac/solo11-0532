"""Two priority loads, a lossless bounded energy store and trial-close pickups."""
from fractions import Fraction

from .values import Rejection, exact, fields, number, require

TRIALS = ('critical', 'ordinary', 'both')
ACTIONS = (*TRIALS, 'wait')


def create(c):
    fields(c, 'Smax', 'S', 'critical', 'ordinary',
           optional=('close_critical', 'close_ordinary'))
    cap = number(c, 'Smax', positive=True)
    stored = number(c, 'S', high=cap)
    critical = number(c, 'critical', positive=True)
    ordinary = number(c, 'ordinary')
    close = {'critical': number(c, 'close_critical') if 'close_critical' in c else Fraction(0),
             'ordinary': number(c, 'close_ordinary') if 'close_ordinary' in c else Fraction(0)}
    return {'buses': dict(S=stored, S_Wh=stored/3600, close=close),
            'critical_loads': dict(name='critical', P=critical, mode='ON'),
            'ordinary_loads': dict(name='ordinary', P=ordinary,
                                   mode='ON' if ordinary else 'DISABLED')}


def closed_names(trial):
    return {'critical': ('critical',), 'ordinary': ('ordinary',),
            'both': ('critical', 'ordinary')}[trial]


def validate_loads(critical, ordinary, trial):
    if trial in (None, 'wait'):
        return ()
    if trial not in TRIALS:
        raise Rejection('UNKNOWN_TRIAL', trial=trial)
    targets = closed_names(trial)
    loads = {'critical': critical, 'ordinary': ordinary}
    for name in targets:
        if loads[name]['mode'] != 'CUT':
            raise Rejection('LOAD_NOT_CUT', load=name, mode=loads[name]['mode'])
    if 'ordinary' in targets and 'critical' not in targets and critical['mode'] != 'ON':
        raise Rejection('CRITICAL_NOT_ON')
    return targets


def validate(bus, critical, ordinary, trial):
    if trial in (None, 'wait'):
        return ()
    if trial not in TRIALS:
        raise Rejection('UNKNOWN_TRIAL', trial=trial)
    close = bus.get('close', {})
    if not any(exact(close.get(name, 0)) > 0 for name in closed_names(trial)):
        raise Rejection('TRIAL_UNAVAILABLE', trial=trial)
    return validate_loads(critical, ordinary, trial)


def closing_cost(bus, trial, attempted=True):
    if not attempted or trial in (None, 'wait'):
        return Fraction(0)
    close = bus.get('close', {})
    return sum(exact(close.get(name, 0)) for name in closed_names(trial))


def step(c, bus, critical, ordinary, G, trial=None):
    """Settle one bus interval.

    ``trial`` is the optional trial-close action of a joint tick: contactor
    energy is paid at the start of the interval out of the opening store, then
    the effective generation ``G`` settles both the already energized demand
    and any picked-up loads.  A picked-up load that cannot take its full
    interval demand stays CUT; ordinary cannot be picked up without critical.
    Rejecting here happens only after the pickups were due, on top of the
    demand of every load that was already ON; the caller books that energy
    under its own assumption.  ``attempted`` reports the contactor energy.
    """
    attempted = closing_cost(bus, trial)
    old = exact(bus['S'])
    if attempted:
        demand = sum(exact(load['P']) for load in (critical, ordinary)
                     if load['mode'] == 'ON')
        if old < attempted + demand:
            raise Rejection('INSUFFICIENT_CLOSING_ENERGY', required=attempted,
                            available=old, demand=demand)
    remaining = old - attempted + G
    picked = set() if trial in (None, 'wait') else set(closed_names(trial))
    supply = {}
    states = {}
    picked_up = []
    critical_live = None
    for load in (critical, ordinary):
        name = load['name']
        demand = exact(load['P'])
        mode = load['mode']
        served = Fraction(0)
        if mode == 'DISABLED':
            reason = mode
        elif name == 'ordinary' and critical_live is False:
            mode, reason = 'CUT', 'CRITICAL_CUT'
        elif mode == 'CUT' and name not in picked:
            reason = 'CUT'
        elif remaining < demand:
            mode, reason = 'CUT', 'INSUFFICIENT_ENERGY'
        else:
            if mode == 'CUT':
                mode, reason, picked_up = 'ON', 'TRIAL_CLOSED', picked_up + [name]
            else:
                reason = 'SUPPLIED'
            served = demand
        if name == 'critical':
            critical_live = mode == 'ON'
        remaining -= served
        states[name] = dict(load, mode=mode)
        supply[name] = dict(before=load['mode'], after=mode, demand=demand,
                            served=served, unmet=demand-served, reason=reason)
    cap = exact(c['Smax'])
    stored = min(cap, remaining)
    spill = remaining - stored
    total = sum(row['served'] for row in supply.values())
    require(G >= 0 and 0 <= old <= cap and 0 <= stored <= cap and spill >= 0
            and attempted >= 0 and G + old == stored + total + spill + attempted,
            'bus balance')
    next_bus = dict(bus, S=stored, S_Wh=stored/3600)
    return next_bus, states, dict(G=G, G_Wh=G/3600, before=bus, after=next_bus,
                                 trial=trial or 'wait', attempted=attempted,
                                 picked_up=picked_up, loads=supply, served=total,
                                 spill=spill, closing=attempted)


def step_chain(c, cylinder, tank, d, A, data, parked):
    """Run the hydraulic chain, then settle the bus under one trial tick.

    Generation is set by oil, current limit and parking only; the contactor
    energy is a bus-side outflow paid from the opening store before the
    effective generation is credited.
    """
    from . import hydraulics

    return hydraulics.step(c, cylinder, tank, d, A, data, parked)


def rearm(bus, critical, ordinary, data):
    name = data['load']
    if name not in ('critical', 'ordinary'):
        raise Rejection('UNKNOWN_LOAD')
    loads = {'critical': critical, 'ordinary': ordinary}
    load = loads[name]
    if load['mode'] != 'CUT':
        raise Rejection('LOAD_NOT_CUT', mode=load['mode'])
    if name == 'ordinary' and critical['mode'] != 'ON':
        raise Rejection('CRITICAL_NOT_ON')
    required = sum(exact(row['P']) for key, row in loads.items()
                   if key == name or row['mode'] == 'ON')
    if exact(bus['S']) < required:
        raise Rejection('INSUFFICIENT_RESERVE', required=required, available=bus['S'])
    return dict(load, mode='ON'), required
