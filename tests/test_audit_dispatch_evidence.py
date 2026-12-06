"""Dispatch-evidence reviews for disputed release requests on joint samples.

Every scenario is built only through the public ``write`` entry using healthy
books first (which must pass the strict audit), then a test-only copy of the
sample row is altered so the ledger ``g`` and the same-tick sample ``g``
disagree while every other raw field stays identical.  The audit must keep
reporting the strict ``AUDIT_MISMATCH`` while its read-only dispatch review
says whether the critical load can still be fixed at ON or CUT.
"""
import json

from wave_energy.audit import STATE_LIMIT, audit
from wave_energy.service import write
from wave_energy.values import exact

from tests.support import DatabaseCase


FLOAT_CONFIG = dict(Z=2, s=2, H=2, K=2, C=0, z=0)


def hydraulic_config(tank=1, v0=10, imax=10):
    return dict(L=2, M=2, V0=v0, Pa=100, P0=2, k=2, x=0, v=tank, V=10,
                Imax=imax, eta=1)


def bus_config(capacity=4, stored=1):
    return dict(Smax=capacity, S=stored, critical=1, ordinary=0)


def make_config(tank=1, v0=10, imax=10, capacity=4, stored=1):
    return {'float': FLOAT_CONFIG,
            'hydraulic': dict(hydraulic_config(tank, v0, imax), M=tank),
            'bus': bus_config(capacity, stored)}

class DispatchEvidenceTests(DatabaseCase):
    def create_joint(self, name, config):
        result = write(self.db, 'joint create',
                       dict(scene_id=name, request_id='create',
                            expected_version=0, config=config))
        self.assertTrue(result['ok'], result)
        return result

    def still_step(self, name, tick, g, request_id=None, sample_id=None):
        result = write(self.db, 'joint step',
                       dict(scene_id=name, request_id=request_id or f'step-{tick}',
                            sample_id=sample_id or f'sample-{tick}',
                            expected_version=tick + 1, tick=tick, h=0, F=0, g=g))
        self.assertTrue(result['ok'], result)
        return result

    def tamper_sample_g(self, name, tick, new_g):
        row = self.db.execute('SELECT payload FROM samples WHERE scene_id=? AND tick=?',
                              (name, tick)).fetchone()
        payload = json.loads(row['payload'])
        payload['g'] = new_g
        self.db.execute('UPDATE samples SET payload=? WHERE scene_id=? AND tick=?',
                        (json.dumps(payload, sort_keys=True, separators=(',', ':')),
                         name, tick))

    def snapshot(self):
        tables = ('scenes', 'facts', 'receipts', 'samples', 'maintenance', 'floats',
                  'moorings', 'cylinders', 'accumulators', 'buses', 'critical_loads',
                  'ordinary_loads', 'heave_frames', 'pump_entries', 'generation_entries',
                  'bus_entries', 'supply_entries')
        return {table: [tuple(row) for row in
                        self.db.execute(f'SELECT * FROM {table} ORDER BY 1,2')]
                for table in tables}

    def rearm(self, name, version, request_id, load='critical'):
        return write(self.db, 'bus rearm',
                     dict(scene_id=name, request_id=request_id,
                          expected_version=version, load=load))

    def assert_strict_mismatch(self, report, tick):
        self.assertFalse(report['ok'])
        self.assertEqual(report['code'], 'AUDIT_MISMATCH')
        self.assertEqual(report['object'], 'samples')
        self.assertEqual(report['tick'], tick)
        self.assertEqual(report['columns'], ['payload'])
        self.assertEqual(json.loads(report['expected']['payload'])['g'],
                         self.ledger_g(report, tick))
        self.assertEqual(json.loads(report['actual']['payload'])['g'],
                         self.sample_g(report, tick))

    def ledger_g(self, report, tick):
        return json.loads(report['expected']['payload'])['g']

    def sample_g(self, report, tick):
        return json.loads(report['actual']['payload'])['g']

    def test_initial_energy_dispute_still_confirms_critical_on(self):
        name = 'still/on'
        self.create_joint(name, make_config(stored=1))
        self.still_step(name, 0, 0)
        self.still_step(name, 1, 1)
        self.assertTrue(audit(self.db, name)['ok'])

        self.tamper_sample_g(name, 0, 1)
        before = self.snapshot()
        report = audit(self.db, name)
        self.assert_strict_mismatch(report, 0)
        self.assertEqual(self.snapshot(), before)

        evidence = report['dispatch_evidence']
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence['disputed_ticks'],
                         [dict(tick=0, ledger_value=0, sample_value=1)])
        self.assertEqual(evidence['interpretations'], {'0': [0, 1]})
        self.assertEqual(evidence['critical_state'], 'ON')
        self.assertEqual(evidence['method'], 'concrete')
        self.assertEqual(evidence['concrete_states'], 2)
        self.assertEqual(evidence['state_envelope'], None)
        # Both interpretations feed the critical group on tick 1 and converge
        # on the head physical state; the tick-0 oil/energy pairing differs.
        head_states = {(trace[-1]['detail']['tank_v'], trace[-1]['detail']['bus_S'])
                       for trace in evidence['traces']}
        self.assertEqual(head_states, {(0, '2')})
        tick0 = {trace[0]['g']: trace[0]['detail'] for trace in evidence['traces']}
        self.assertEqual((tick0[0]['tank_v'], tick0[0]['bus_S']), (1, '0'))  # (1 L, 0 J)
        self.assertEqual((tick0[1]['tank_v'], tick0[1]['bus_S']), (0, '3'))  # (0 L, 3 J)
        for trace in evidence['traces']:
            self.assertEqual(trace[0]['detail']['critical'], 'ON')
            self.assertEqual(trace[1]['detail']['critical'], 'ON')
        self.assertEqual(evidence['rejected_branches'], [])
        self.assertEqual(self.snapshot(), before)

    def test_zero_initial_energy_dispute_is_unverified_until_rearm_accepted(self):
        name = 'still/cut'
        self.create_joint(name, make_config(stored=0))
        self.still_step(name, 0, 0)
        self.still_step(name, 1, 1)
        self.assertTrue(audit(self.db, name)['ok'])

        self.tamper_sample_g(name, 0, 1)
        report = audit(self.db, name)
        self.assert_strict_mismatch(report, 0)
        evidence = report['dispatch_evidence']
        self.assertEqual(evidence['critical_state'], 'UNVERIFIED')
        self.assertEqual(evidence['method'], 'concrete')
        modes = {trace[-1]['detail']['critical'] for trace in evidence['traces']}
        self.assertEqual(modes, {'ON', 'CUT'})
        finals = {(trace[-1]['detail']['tank_v'], trace[-1]['detail']['bus_S'],
                   trace[-1]['detail']['critical']) for trace in evidence['traces']}
        # g=0 interpretation: cut on tick 0 and stays cut, bus holds 3 J.
        # g=1 interpretation: never cut, bus ends with 1 J after tick 1.
        self.assertIn((0, '3', 'CUT'), finals)
        self.assertIn((0, '1', 'ON'), finals)
        self.assertEqual(evidence['evidence'], [])
        self.assertEqual(evidence['rejected_branches'], [])

        # A successful rearm on the 0 L book excludes the always-ON reading.
        head = self.db.execute('SELECT version, tick FROM scenes WHERE scene_id=?',
                               (name,)).fetchone()
        rearm = self.rearm(name, head['version'], 'rearm-0')
        self.assertTrue(rearm['ok'], rearm)
        self.assertEqual(rearm['version'], head['version'] + 1)
        self.assertEqual(rearm['next_tick'], head['tick'])
        confirmed = audit(self.db, name)
        self.assert_strict_mismatch(confirmed, 0)
        review = confirmed['dispatch_evidence']
        self.assertEqual(review['critical_state'], 'ON')
        self.assertEqual(len(review['evidence']), 1)
        receipt = review['evidence'][0]
        self.assertEqual(receipt['kind'], 'successful_rearm')
        self.assertEqual(receipt['load'], 'critical')
        self.assertEqual(receipt['tick'], head['tick'])
        self.assertEqual(receipt['version'], head['version'] + 1)
        self.assertEqual(review['head_version'], head['version'] + 1)
        # The interpretation that kept the load ON can no longer rearm it:
        # that branch is pruned by the committed LOAD_NOT_CUT condition, and
        # only the formerly-CUT interpretation survives (now ON after rearm).
        self.assertEqual(review['rejected_branches'],
                         [dict(version=head['version'] + 1, command='bus rearm',
                               reason='LOAD_NOT_CUT')])
        surviving = review['traces']
        self.assertEqual(len(surviving), 1)
        self.assertEqual(surviving[0][-1]['version'], head['version'] + 1)
        self.assertEqual(surviving[0][-1]['command'], 'bus rearm')
        self.assertEqual(surviving[0][-1]['detail']['load'], 'critical')
        self.assertEqual(exact(surviving[0][-1]['detail']['reserve']), 3)
        self.assertEqual(exact(surviving[0][-1]['detail']['required']), 1)
        self.assertTrue(any('CUT' in item['basis'] for item in review['evidence']))

    def test_rearm_rejection_on_other_book_keeps_review_unverified(self):
        # Reverse control: the book actually settled each tick with g=1.
        name = 'still/reverse'
        self.create_joint(name, make_config(stored=0))
        self.still_step(name, 0, 1)
        self.still_step(name, 1, 1)
        self.assertTrue(audit(self.db, name)['ok'])

        self.tamper_sample_g(name, 0, 0)
        head = self.db.execute('SELECT version, tick FROM scenes WHERE scene_id=?',
                               (name,)).fetchone()
        rejected = self.rearm(name, head['version'], 'rearm-rejected')
        self.assertFalse(rejected['ok'])
        self.assertEqual(rejected['code'], 'LOAD_NOT_CUT')
        self.assertEqual(rejected['version'], head['version'])
        self.assertEqual(rejected['next_tick'], head['tick'])
        # Rejection receipts add no fact and change no asset state.
        self.assertEqual(self.db.execute(
            'SELECT COUNT(*) FROM facts WHERE scene_id=?', (name,)).fetchone()[0],
                         head['version'])

        report = audit(self.db, name)
        self.assert_strict_mismatch(report, 0)
        evidence = report['dispatch_evidence']
        self.assertEqual(evidence['critical_state'], 'UNVERIFIED')
        self.assertEqual(evidence['evidence'], [])
        # The tick-0 dispute remains visible on both books' reviews.
        self.assertEqual([row['tick'] for row in evidence['disputed_ticks']], [0])
        self.assertEqual(evidence['disputed_ticks'][0],
                         dict(tick=0, ledger_value=1, sample_value=0))

    def test_long_ledger_uses_conservative_bounds_beyond_state_limit(self):
        name = 'still/long'
        self.create_joint(name, make_config(tank=24, v0=40, imax=100,
                                            capacity=1000, stored=30))
        for tick in range(24):
            self.still_step(name, tick, 0)
        self.assertTrue(audit(self.db, name)['ok'])

        for tick in range(24):
            self.tamper_sample_g(name, tick, 1)
        before = self.snapshot()
        report = audit(self.db, name)
        self.assert_strict_mismatch(report, 0)
        evidence = report['dispatch_evidence']
        self.assertEqual([row['tick'] for row in evidence['disputed_ticks']],
                         list(range(24)))
        self.assertEqual(evidence['critical_state'], 'ON')
        self.assertEqual(evidence['method'], 'conservative_envelope')
        self.assertIsNone(evidence['concrete_states'])
        envelope = evidence['state_envelope']
        self.assertEqual(envelope['tank_v'], [0, 24])
        self.assertEqual(exact(envelope['bus_S'][0]) >= 0, True)
        self.assertEqual(envelope['critical_modes'], ['ON'])
        self.assertEqual(evidence['state_limit'], STATE_LIMIT)
        self.assertEqual(STATE_LIMIT, 16)
        # The collapse is logged at a real fact boundary and never silently
        # drops the 17th concrete possibility.
        collapse = [entry for entry in evidence['envelope_log']
                    if '保守包络' in entry.get('detail', '')]
        self.assertEqual(len(collapse), 1)
        self.assertEqual(evidence['rejected_branches'], [])
        self.assertEqual(self.snapshot(), before)

    def test_audit_never_writes_samples_receipts_or_asset_state(self):
        name = 'still/readonly'
        self.create_joint(name, make_config(stored=1))
        self.still_step(name, 0, 0)
        self.still_step(name, 1, 1)
        self.tamper_sample_g(name, 0, 1)

        before = self.snapshot()
        for _ in range(3):
            report = audit(self.db, name)
            self.assertFalse(report['ok'])
            self.assertIn('dispatch_evidence', report)
        self.assertEqual(self.snapshot(), before)

        # A healthy scene keeps the original strict success shape untouched.
        healthy = 'still/healthy'
        self.create_joint(healthy, make_config(stored=1))
        self.still_step(healthy, 0, 0)
        clean_before = self.snapshot()
        clean = audit(self.db, healthy)
        self.assertTrue(clean['ok'])
        self.assertNotIn('dispatch_evidence', clean)
        self.assertEqual(clean['committed_facts'], 2)
        self.assertEqual(self.snapshot(), clean_before)
