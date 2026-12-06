"""Two priority loads and a lossless bounded energy store."""
from fractions import Fraction

from .values import Rejection, exact, fields, number, require


def create(c):
    fields(c, 'Smax', 'S', 'critical', 'ordinary')
    cap = number(c, 'Smax', positive=True)
    stored = number(c, 'S', high=cap)
    critical = number(c, 'critical', positive=True)
    ordinary = number(c, 'ordinary')
    return {'buses': dict(S=stored, S_Wh=stored/3600),
            'critical_loads': dict(name='critical', P=critical, mode='ON'),
            'ordinary_loads': dict(name='ordinary', P=ordinary,
                                   mode='ON' if ordinary else 'DISABLED')}


def step(c, bus, critical, ordinary, G, ordinary_action='AUTO'):
    """Settle one beat with critical priority.

    ``ordinary_action`` is ``'AUTO'`` (the historical behaviour: the ordinary
    load is served whenever its mode is ON and energy remains) or ``'IDLE'``
    for a signed shift sheet decision to leave the ordinary group unassigned
    this beat: its recorded demand stays visible, it receives zero energy and
    its connected ``ON`` mode is preserved.
    """
    if ordinary_action not in ('AUTO', 'IDLE'):
        raise Rejection('INVALID_FIELDS', field='ordinary_action')
    old = exact(bus['S'])
    remaining = old + G
    supply = {}
    states = {}
    for load in (critical, ordinary):
        name = load['name']
        demand = exact(load['P'])
        mode = load['mode']
        served = Fraction(0)
        if mode != 'ON':
            reason = mode
        elif name == 'ordinary' and ordinary_action == 'IDLE':
            mode, reason = 'ON', 'SHIFT_IDLE'
        elif name == 'ordinary' and states['critical']['mode'] != 'ON':
            mode, reason = 'CUT', 'CRITICAL_CUT'
        elif remaining < demand:
            mode, reason = 'CUT', 'INSUFFICIENT_ENERGY'
        else:
            served, reason = demand, 'SUPPLIED'
        remaining -= served
        states[name] = dict(load, mode=mode)
        supply[name] = dict(before=load['mode'], after=mode, demand=demand,
                            served=served, unmet=demand-served, reason=reason)
    cap = exact(c['Smax'])
    stored = min(cap, remaining)
    spill = remaining - stored
    total = sum(row['served'] for row in supply.values())
    require(G >= 0 and 0 <= old <= cap and 0 <= stored <= cap and spill >= 0
            and G + old == stored + total + spill, 'bus balance')
    next_bus = dict(S=stored, S_Wh=stored/3600)
    return next_bus, states, dict(G=G, G_Wh=G/3600, before=bus, after=next_bus,
                                 loads=supply, served=total, spill=spill)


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
