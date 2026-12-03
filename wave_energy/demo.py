"""Run the synthetic handover scenarios through the command dispatcher."""
from pathlib import Path

from .values import parse


FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'


def demo(dispatch, db):
    cases = parse((FIXTURES / 'handover.json').read_text(encoding='utf-8'))
    results = {}
    for name, commands in cases.items():
        receipts = []
        for item in commands:
            result = dispatch(db, item['command'], data=item['input'])
            expected = item.get('reject')
            if (result['ok'] != (expected is None)
                    or (expected is not None and result.get('code') != expected)):
                return dict(ok=False, code='DEMO_UNEXPECTED_RESULT', case=name,
                            expected=expected, received=result)
            receipts.append(result)
        scene = commands[0]['input']['scene_id']
        projection = dispatch(db, 'joint show', scene=scene)
        results[name] = dict(receipts=receipts, state=projection['state'],
                             version=projection['version'], next_tick=projection['next_tick'])
    return dict(ok=True, cases=results)
