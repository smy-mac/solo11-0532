"""Single-action cylinder, valve events and discrete gas accumulator."""
from .values import (Rejection, clamp, exact, integer, number,
                     optional_fields, require)


def energy(c, v):
    return exact(c['P0']) * v + exact(c['k']) * v**2 / 2


def accumulator(c, v):
    return dict(v=v, gas_volume=c['V0'] - v,
                pressure=exact(c['Pa']) + exact(c['P0']) + exact(c['k']) * v,
                E=energy(c, v))


def create(c, allow_interval=False):
    names = ('L', 'M', 'V0', 'Pa', 'P0', 'k', 'x', 'v', 'V', 'Imax', 'eta')
    if allow_interval:
        names += ('interval',)
    optional_fields(c, names)
    if 'interval' in c:
        _interval(c)
    L = integer(c, 'L', 1, 1000)
    M = integer(c, 'M', 1, 1000)
    integer(c, 'V0', M + 1, 10000)
    for name in ('Pa', 'P0', 'k', 'V'):
        number(c, name, positive=True)
    number(c, 'Imax')
    number(c, 'eta', high=1, positive=True)
    x = integer(c, 'x', 0, L)
    v = integer(c, 'v', 0, M)
    return {'cylinders': dict(x=x, valve='HEALTHY', locked=False,
                              repair_generation=0, lock_generation=0),
            'accumulators': accumulator(c, v)}


def _interval(c):
    if c.get('interval', 'whole') not in ('whole', 'half'):
        raise Rejection('INVALID_INTERVAL', field='interval')


def maximum(limit, cost, budget):
    low, high = 0, limit + 1
    while high - low > 1:
        middle = (low + high) // 2
        if cost(middle) <= budget:
            low = middle
        else:
            high = middle
    return low


def pump(c, cylinder, tank, d, A, parked, half=None):
    x, v = cylinder['x'], tank['v']
    x1 = x if parked else clamp(x + d, 0, c['L'])
    q = max(0, x1 - x)
    # A split tick pumps after the first half: the first-half draw may have
    # freed cylinder volume, but the second-half pressure gate is the piston.
    room = (c['L'] if half == 'second' else c['M']) - v
    relief_rate = exact(c['P0']) + exact(c['k']) * c['M']
    old_E = exact(tank['E'])

    def cost(n):
        return energy(c, v + min(n, room)) - old_E + relief_rate * max(0, n - room)

    candidate = maximum(q, cost, A)
    reason = 'ENERGY_LIMIT' if candidate < q else 'ACCEPTED'
    settled = candidate
    next_cylinder = dict(cylinder, x=x1)
    if parked or cylinder['locked'] or cylinder['valve'] == 'INLET_STUCK':
        settled = 0
        reason = ('PARKED' if parked else 'LOCKED' if cylinder['locked'] else 'INLET_STUCK')
    elif cylinder['valve'] == 'RELIEF_STUCK' and candidate > room:
        settled = 0
        reason = 'RELIEF_LOCKOUT'
        next_cylinder.update(locked=True, lock_generation=cylinder['lock_generation'] + 1)
    a = min(settled, room)
    r = settled - a
    B = cost(settled)
    relief = relief_rate * r
    mechanical = A - B
    pumped = accumulator(c, v + a)
    require(0 <= mechanical and 0 <= B and 0 <= relief and 0 <= x1 <= c['L']
            and 0 <= v + a <= c['M'] and 0 <= settled <= q
            and A + old_E == mechanical + relief + pumped['E'], 'pump balance')
    return next_cylinder, pumped, dict(
        before=cylinder, after=next_cylinder, tank_before=tank, tank_pumped=pumped,
        d=d, A=A, q=q, discarded=d - (x1 - x), refill=max(0, x - x1),
        half=half, room=room,
        candidate=candidate, candidate_a=min(candidate, room),
        candidate_r=max(0, candidate - room), candidate_B=cost(candidate),
        n=settled, a=a, r=r, B=B, relief=relief, mechanical=mechanical, reason=reason)


def draw(c, cylinder, tank, m, half=None):
    """Release m litres and convert them to bus energy for one half second."""
    v = tank['v']
    eta = exact(c['eta'])
    m = min(m, v)
    old_E = exact(tank['E'])
    D = old_E - energy(c, v - m)
    G = eta * D
    loss = D - G
    end = accumulator(c, v - m)
    cap = exact(c['V']) * exact(c['Imax'])
    require(G <= cap and loss >= 0 and 0 <= end['v'] <= c['M']
            and old_E == end['E'] + G + loss, 'generator balance')
    return end, dict(m=m, D=D, G=G, G_Wh=G/3600,
                     current=G/exact(c['V']),
                     budget=cap, loss=loss, tank_after=end, half=half)


def generate(c, cylinder, tank, g, parked, half=None):
    budget = exact(c['V']) * exact(c['Imax'])
    eta = exact(c['eta'])

    def cost(m):
        return eta * (exact(tank['E']) - energy(c, tank['v'] - m))

    reasons = []
    if parked or cylinder['locked']:
        m = 0
        if g:
            reasons.append('PARKED' if parked else 'LOCKED')
    else:
        m = maximum(min(tank['v'], g), cost, budget)
        if g > tank['v']:
            reasons.append('INSUFFICIENT_OIL')
        if m < min(tank['v'], g):
            reasons.append('CURRENT_LIMIT')
    end, entry = draw(c, cylinder, tank, m, half)
    entry.update(g=g, unserved=g - m, reasons=reasons)
    return end, entry


def step(c, cylinder, tank, d, A, data, parked):
    g = integer(data, 'g', 0, 1000)
    cylinder, pumped, pumping = pump(c, cylinder, tank, d, A, parked)
    end, generation = generate(c, cylinder, pumped, g, parked)
    require(A + exact(tank['E']) == end['E'] + pumping['mechanical'] + pumping['relief']
            + generation['loss'] + generation['G'], 'hydraulic balance')
    return cylinder, end, pumping, generation


def fault(cylinder, data):
    valve = data['valve']
    if valve not in ('INLET_STUCK', 'RELIEF_STUCK'):
        raise Rejection('INVALID_FAULT')
    if cylinder['valve'] != 'HEALTHY' or cylinder['locked']:
        raise Rejection('VALVE_ALREADY_FAULTED')
    return dict(cylinder, valve=valve, repair_generation=cylinder['repair_generation'] + 1)


def repair(cylinder, data):
    for name in ('repair_generation', 'lock_generation'):
        if integer(data, name, 0, 2**63 - 2) != cylinder[name]:
            raise Rejection('REPAIR_GENERATION_MISMATCH', field=name, current=cylinder[name])
    if cylinder['valve'] == 'HEALTHY' and not cylinder['locked']:
        raise Rejection('NO_ACTIVE_FAULT')
    if data['valve'] != cylinder['valve'] or data['bench_passed'] is not True:
        raise Rejection('REPAIR_CHECK_REQUIRED')
    return dict(cylinder, valve='HEALTHY', locked=False)
