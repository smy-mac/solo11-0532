"""Input validation and canonical exact JSON."""
import json
import re
from fractions import Fraction


class Rejection(Exception):
    def __init__(self, code, **details):
        self.code = code
        self.details = details
        super().__init__(code)


class InvariantError(Exception):
    pass


def invalid(value):
    raise ValueError(f'Non-integer JSON number: {value}')


def object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def parse(text):
    return json.loads(text, object_pairs_hook=object_pairs,
                      parse_float=invalid, parse_constant=invalid)


def encode(value):
    if isinstance(value, Fraction):
        return [str(value.numerator), str(value.denominator)]
    raise TypeError(type(value))


def dump(value):
    return json.dumps(value, default=encode, ensure_ascii=True, sort_keys=True,
                      separators=(',', ':'))


def exact(value):
    if isinstance(value, list):
        return Fraction(int(value[0]), int(value[1]))
    return Fraction(value)


def pair(value):
    """Canonical JSON pair for an exact quantity."""
    value = exact(value)
    return [str(value.numerator), str(value.denominator)]


def fields(data, *names):
    if not isinstance(data, dict):
        raise Rejection('INVALID_OBJECT')
    missing = sorted(set(names) - data.keys())
    extra = sorted(data.keys() - set(names))
    if missing or extra:
        raise Rejection('INVALID_FIELDS', missing=missing, extra=extra)


def optional_fields(data, names):
    """Allow keys in ``names`` but only require the non-``interval`` core."""
    if not isinstance(data, dict):
        raise Rejection('INVALID_OBJECT')
    core = tuple(name for name in names if name != 'interval')
    missing = sorted(set(core) - data.keys())
    extra = sorted(data.keys() - set(names))
    if missing or extra:
        raise Rejection('INVALID_FIELDS', missing=missing, extra=extra)


def integer(data, key, low, high):
    value = data.get(key)
    if type(value) is not int or not low <= value <= high:
        raise Rejection('INVALID_INTEGER', field=key, minimum=low, maximum=high)
    return value


def number(data, key, low=0, high=10**9, positive=False):
    raw = data.get(key)
    if type(raw) is not int and not (isinstance(raw, str) and
                                    re.fullmatch(r'-?[0-9]+(?:\.[0-9]{1,6})?', raw)):
        raise Rejection('INVALID_DECIMAL', field=key)
    value = Fraction(raw)
    if not low <= value <= high or (positive and value <= 0):
        raise Rejection('OUT_OF_RANGE', field=key)
    return value


def identity(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise Rejection('INVALID_ID', field=key)
    return value


def clamp(value, low, high):
    return max(low, min(high, value))


def require(condition, name):
    if not condition:
        raise InvariantError(name)
