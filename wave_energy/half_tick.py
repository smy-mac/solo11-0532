"""Optional half-tick allocation of one integer release request inside a joint tick.

A split tick divides the wave sample's integer release request ``g`` into a
first-half release ``g1`` from the tick-opening oil and a second-half release
``g2`` from the oil left after the single pump stroke.  ``g1 + g2 == g``; only
``g2`` may come from post-pump inventory.  Each half settles its own
``V * Imax`` generation budget and its own half-second bus demand.
"""
from fractions import Fraction

from . import electrical, heave, hydraulics
from .values import Rejection, exact, pair, require


def tank_view(tank):
    return dict(v=tank['v'], gas_volume=tank['gas_volume'],
                pressure=pair(tank['pressure']), E=pair(tank['E']))


def generation_view(entry, half):
    return dict(half=half, g=entry['g'], m=entry['m'], unserved=entry['unserved'],
                reasons=list(entry['reasons']), D=pair(entry['D']), G=pair(entry['G']),
                G_Wh=pair(entry['G_Wh']), budget=pair(entry['budget']),
                loss=pair(entry['loss']), current=pair(entry['current']),
                tank_after=tank_view(entry['tank_after']))


def pump_view(entry):
    view = {key: entry[key] for key in ('d', 'q', 'discarded', 'refill', 'candidate',
                                        'candidate_a', 'candidate_r', 'n', 'a', 'r',
                                        'reason', 'half', 'room')}
    for key in ('A', 'candidate_B', 'B', 'relief', 'mechanical'):
        view[key] = pair(entry[key])
    view['before'] = dict(entry['before'])
    view['after'] = dict(entry['after'])
    view['tank_before'] = tank_view(entry['tank_before'])
    view['tank_pumped'] = tank_view(entry['tank_pumped'])
    return view


def stored_view(state):
    return dict(S=pair(state['S']), S_Wh=pair(state['S_Wh']))


def bus_view(delivery):
    return dict(G=pair(delivery['G']), G_Wh=pair(delivery['G_Wh']),
                before=stored_view(delivery['before']), after=stored_view(delivery['after']),
                served=pair(delivery['served']), spill=pair(delivery['spill']),
                loads={name: dict(row, demand=pair(row['demand']),
                                  served=pair(row['served']), unmet=pair(row['unmet']))
                       for name, row in delivery['loads'].items()})


def load_view(state):
    return dict(name=state['name'], P=pair(state['P']), mode=state['mode'])


def supplied(states, name):
    return Fraction(int(states[name]['mode'] == 'ON'))


class Context:
    """Tick-fixed inputs shared by every candidate allocation."""

    def __init__(self, c, states, data, frame=None):
        self.cylinder, self.tank, self.bus = (states['cylinders'], states['accumulators'],
                                              states['buses'])
        self.critical, self.ordinary = states['critical_loads'], states['ordinary_loads']
        if frame is None:
            self.body, self.cable, self.frame = heave.step(
                c['float'], states['floats'], states['moorings'], data, False)
        else:
            self.frame = frame
            self.body, self.cable = frame['after'], frame['cable_after']
        self.d, self.A = self.frame['d'], self.frame['A']
        self.parked = self.body['mode'] == 'PARKED'


class Allocation:
    """One ``g1``/``g2`` split simulated to the end of the joint tick."""

    def __init__(self, c, ctx, g1, g2):
        self.g1, self.g2 = g1, g2
        hc = c['hydraulic']
        self.first_end, self.first_gen = hydraulics.generate(
            hc, ctx.cylinder, ctx.tank, g1, ctx.parked, 'first')
        self.bus1, self.states1, self.first_bus = electrical.step(
            c['bus'], ctx.bus, ctx.critical, ctx.ordinary, self.first_gen['G'])
        self.cylinder_after, self.tank_pumped, self.pump = hydraulics.pump(
            hc, ctx.cylinder, self.first_end, ctx.d, ctx.A, ctx.parked, 'second')
        self.second_end, self.second_gen = hydraulics.generate(
            hc, self.cylinder_after, self.tank_pumped, g2, ctx.parked, 'second')
        self.bus_end, self.states2, self.second_bus = electrical.step(
            c['bus'], self.bus1, self.states1['critical'], self.states1['ordinary'],
            self.second_gen['G'])
        self.cable = ctx.cable
        self._balance(ctx)

    def _balance(self, ctx):
        # Generated energy is not an output in its own right: it appears in
        # the second bus ledger as stored, supplied or spilled energy.
        old = (ctx.frame['W'] + exact(ctx.frame['cable_before']['U'])
               + exact(ctx.tank['E']) + exact(ctx.bus['S']))
        new = (exact(ctx.cable['U']) + exact(self.second_end['E'])
               + exact(self.bus_end['S']) + self.pump['mechanical'] + self.pump['relief']
               + self.first_gen['loss'] + self.second_gen['loss']
               + self.first_bus['served'] + self.first_bus['spill']
               + self.second_bus['served'] + self.second_bus['spill'])
        require(old == new, 'split joint balance')
        self.balance = (old, new)

    @property
    def critical(self):
        return supplied(self.states1, 'critical') + supplied(self.states2, 'critical')

    @property
    def ordinary(self):
        return supplied(self.states1, 'ordinary') + supplied(self.states2, 'ordinary')

    @property
    def tank_E(self):
        return Fraction(self.second_end['E'])

    @property
    def bus_S(self):
        return Fraction(self.bus_end['S'])

    def view(self):
        return dict(g1=self.g1, g2=self.g2,
                    generation=[generation_view(self.first_gen, 'first'),
                                generation_view(self.second_gen, 'second')],
                    pump=pump_view(self.pump),
                    bus=[bus_view(self.first_bus), bus_view(self.second_bus)],
                    supply=[{'critical': load_view(self.states1['critical']),
                             'ordinary': load_view(self.states1['ordinary'])},
                            {'critical': load_view(self.states2['critical']),
                             'ordinary': load_view(self.states2['ordinary'])}],
                    critical=pair(self.critical), ordinary=pair(self.ordinary),
                    inventory=dict(piston=self.cylinder_after['x'],
                                   tank=tank_view(self.second_end),
                                   bus=stored_view(self.bus_end),
                                   cable=dict(U=pair(self.cable['U']),
                                              tension=pair(self.cable['tension']),
                                              mode=self.cable['mode'])),
                    balance=dict(input=pair(self.balance[0]), output=pair(self.balance[1])))


def candidates(c, ctx, g):
    """Enumerate every integer split of ``g`` in stable order."""
    return [Allocation(c, ctx, g1, g - g1) for g1 in range(g + 1)]


def pareto(rows):
    """Drop rows dominated on both retained stores (at least equal, one more)."""
    kept = []
    for row in rows:
        dominated = any(
            other.tank_E >= row.tank_E and other.bus_S >= row.bus_S
            and (other.tank_E > row.tank_E or other.bus_S > row.bus_S)
            for other in rows)
        if not dominated:
            kept.append(row)
    return kept


def rank(rows):
    """Stable order: most retained hydraulic energy, then stored bus energy."""
    return sorted(rows, key=lambda row: (-row.tank_E, -row.bus_S, row.g1))


def schedule(c, ctx, g):
    """Apply critical, ordinary, then storage dominance filters; rank survivors."""
    rows = candidates(c, ctx, g)
    best_critical = max(row.critical for row in rows)
    rows = [row for row in rows if row.critical == best_critical]
    best_ordinary = max(row.ordinary for row in rows)
    rows = [row for row in rows if row.ordinary == best_ordinary]
    return rank(pareto(rows))


def select(rows, allocation):
    """Resolve an explicit ``allocation`` object against the current schedule."""
    if not isinstance(allocation, dict):
        raise Rejection('INVALID_OBJECT')
    missing = sorted({'g1', 'g2'} - allocation.keys())
    extra = sorted(allocation.keys() - {'g1', 'g2'})
    if missing or extra:
        raise Rejection('INVALID_FIELDS', missing=missing, extra=extra)
    g1 = _allocation_int(allocation, 'g1')
    g2 = _allocation_int(allocation, 'g2')
    for row in rows:
        if row.g1 == g1 and row.g2 == g2:
            return row
    raise Rejection('ALLOCATION_NOT_AVAILABLE', g1=g1, g2=g2)


def _allocation_int(data, key):
    value = data.get(key)
    if type(value) is not int or not 0 <= value <= 1000:
        raise Rejection('INVALID_INTEGER', field=key, minimum=0, maximum=1000)
    return value


def preview(c, ctx, g):
    rows = schedule(c, ctx, g)
    return dict(g=g, default=dict(g1=rows[0].g1, g2=rows[0].g2),
                preference='tank_then_bus',
                allocations=[row.view() for row in rows])
