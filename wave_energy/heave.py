"""Floating body, elastic mooring and parking state."""
from fractions import Fraction

from .values import Rejection, clamp, exact, fields, integer, number, require


def mooring(c, z):
    extension = max(0, z - c['s'])
    tension = exact(c['K']) * extension
    return dict(tension=tension, U=tension * extension / 2000,
                mode='TAUT' if extension else 'SLACK')


def create(c):
    fields(c, 'Z', 's', 'K', 'H', 'C', 'z')
    Z = integer(c, 'Z', 1, 1000)
    H = integer(c, 'H', 1, 1000)
    integer(c, 'C', 0, H - 1)
    integer(c, 's', 0, Z)
    number(c, 'K', high=10**6, positive=True)
    z = integer(c, 'z', -Z, Z)
    return {'floats': dict(z=z, mode='RUN', generation=0, calm=0),
            'moorings': mooring(c, z)}


def step(c, body, cable, data, independent):
    h = integer(data, 'h', -1000, 1000)
    force = integer(data, 'F', -10**6, 10**6)
    z = body['z']
    storm = body['mode'] == 'RUN' and abs(h) >= c['H']
    parked = storm or body['mode'] == 'PARKED'
    end = z if parked else clamp(h, -c['Z'], c['Z'])
    calm = min(2, body['calm'] + 1) if parked and abs(h) <= c['C'] else 0
    next_body = dict(z=end, mode='PARKED' if parked else 'RUN',
                     generation=body['generation'] + int(storm), calm=calm)
    next_cable = mooring(c, end)
    d = end - z
    W = Fraction(force * d, 1000)
    old_U = exact(cable['U'])
    A = W + old_U - next_cable['U']
    if W < 0:
        raise Rejection('NEGATIVE_WAVE_WORK')
    if A < 0:
        raise Rejection('INSUFFICIENT_MOORING_WORK')
    transition = None
    if cable['mode'] != next_cable['mode']:
        transition = 'RETENSION' if next_cable['mode'] == 'TAUT' else 'SLACKEN'
    require(W + old_U == next_cable['U'] + A and -c['Z'] <= end <= c['Z']
            and old_U >= 0 and next_cable['U'] >= 0, 'heave balance')
    frame = dict(before=body, after=next_body, cable_before=cable,
                 cable_after=next_cable, transition=transition, storm=storm,
                 d=d, W=W, A=A, external_sink=A if independent else Fraction(0))
    return next_body, next_cable, frame


def resume(body, data, locked):
    generation = integer(data, 'generation', 0, 10000)
    if generation != body['generation']:
        raise Rejection('PARK_GENERATION_MISMATCH', current=body['generation'])
    if body['mode'] != 'PARKED' or body['calm'] != 2:
        raise Rejection('NOT_READY_TO_RESUME', mode=body['mode'], calm=body['calm'])
    if locked:
        raise Rejection('HYDRAULIC_LOCKED')
    return dict(body, mode='RUN', calm=0)
