from wave_energy.audit import audit
from wave_energy.service import show, write
from wave_energy.store import Scene

from tests.support import CASES, DatabaseCase


class HandoverTests(DatabaseCase):
    def case(self, label):
        fixtures = CASES[label]
        name = fixtures[0]['input']['scene_id']
        return name, self.run_fixtures(fixtures)

    def test_inlet_retension_repair_and_load_reconnect(self):
        name, normal = self.case('inlet-normal')
        first = normal[1]['entries']
        self.assertEqual(first['heave']['transition'], 'RETENSION')
        self.energies(first['heave']['cable_after'], U='0.5', tension=1000)
        self.energies(first['heave'], W=20, A='19.5')
        self.energies(first['pump'], a=2, mechanical='11.5')
        self.energies(first['pump']['tank_pumped'], E=8)
        self.energies(first['generation'], m=1, G=5, current=1)
        self.energies(first['supply']['critical'], served=2)
        self.energies(first['supply']['ordinary'], served=3)
        self.energies(Scene(self.db, name).state('accumulators'), v=1)
        name, failure = self.case('inlet-recovery')
        first = failure[2]['entries']
        self.assertEqual(first['heave']['transition'], 'RETENSION')
        self.energies(first['pump'], a=0, mechanical='19.5')
        self.energies(first['generation'], G=0)
        self.assertEqual(first['supply']['critical']['after'], 'CUT')
        self.assertEqual(first['supply']['ordinary']['reason'], 'CRITICAL_CUT')
        self.assertEqual(failure[3]['version'], 3)
        self.assertEqual(failure[5]['entries']['heave']['transition'], 'SLACKEN')
        self.energies(failure[6]['entries']['bus']['after'], S=5)
        self.energies(failure[-1]['entries']['bus']['after'], S=0)
        self.energies(failure[-1]['entries']['supply']['ordinary'], served=3)
        scene = Scene(self.db, name)
        self.assertEqual(scene.state('cylinders')['valve'], 'HEALTHY')
        history = show(self.db, 'joint', name, tick=0)['history']
        for table in ('heave_frames', 'pump_entries', 'generation_entries', 'bus_entries', 'supply_entries'):
            self.assertEqual(history[table][0]['source_id'], history['samples'][0]['source_id'])
        pumps = scene.records('pump_entries')
        self.assertEqual(next(p['tick'] for p in pumps if p['payload']['a']), 2)
        self.assertTrue(audit(self.db, name)['ok'])

    def test_relief_limit_lockout_reopen_and_retained_oil(self):
        _, normal = self.case('relief-normal')
        first = normal[1]['entries']
        self.energies(first['heave'], W=30, A=28)
        self.energies(first['pump'], discarded=1, a=0, q=2, r=2, relief=12, mechanical=16)
        self.energies(first['generation'], g=2, m=1, G=5, unserved=1, budget=5)
        self.assertEqual(first['generation']['reasons'], ['CURRENT_LIMIT'])
        self.energies(first['bus']['after'], S=1)
        fixtures = CASES['relief-recovery']
        self.run_fixtures(fixtures[:2])
        locked = self.apply(fixtures[2])['entries']
        self.energies(locked['pump'], candidate_r=2, r=0, relief=0, mechanical=28)
        self.energies(locked['generation'], G=0)
        self.assertEqual(locked['supply']['critical']['after'], 'CUT')
        name = fixtures[0]['input']['scene_id']
        self.db.close()
        self.db = self.open()
        self.addCleanup(self.db.close)
        scene = Scene(self.db, name)
        self.assertTrue(scene.state('cylinders')['locked'])
        self.assertEqual(scene.state('cylinders')['lock_generation'], 1)
        self.energies(scene.state('accumulators'), pressure=106, v=2, E=8)
        restored = self.run_fixtures(fixtures[3:])
        self.assertFalse(restored[0]['after']['locked'])
        self.assertEqual(restored[0]['after']['x'], 2)
        self.energies(restored[1]['entries']['pump'], q=0, refill=2)
        self.energies(restored[1]['entries']['generation'], m=1, G=5)
        self.energies(restored[1]['entries']['bus']['after'], S=5)
        self.assertEqual(restored[1]['entries']['supply']['critical']['after'], 'CUT')
        self.energies(restored[-1]['entries']['supply']['critical'], served=4)
        self.energies(scene.state('buses'), S=1)
        self.assertTrue(audit(self.db, name)['ok'])

    def test_storm_freeze_calm_and_manual_restart(self):
        _, normal = self.case('storm-normal')
        first = normal[1]['entries']
        self.energies(first['heave']['cable_after'], tension=0)
        self.energies(first['pump'], relief=6)
        self.energies(first['generation'], G=5)
        self.energies(first['bus'], served=3)
        self.energies(first['bus']['after'], S=5)
        name, failed = self.case('storm-recovery')
        first = failed[1]['entries']
        self.assertTrue(first['heave']['storm'])
        self.energies(first['heave'], W=0, A=0, d=0)
        self.energies(first['pump'], relief=0, q=0)
        self.energies(first['generation'], G=0)
        self.energies(first['generation']['tank_after'], v=2)
        self.energies(first['bus'], served=3)
        self.energies(first['bus']['after'], S=0)
        self.assertEqual(failed[2]['entries']['supply']['ordinary']['after'], 'CUT')
        self.assertEqual(failed[3]['calm'], 1)
        self.assertEqual(failed[4]['entries']['heave']['after']['calm'], 2)
        self.assertEqual(failed[5]['after']['mode'], 'RUN')
        self.energies(failed[6]['entries']['bus']['after'], S=5)
        self.assertEqual(failed[6]['entries']['supply']['critical']['after'], 'CUT')
        self.energies(failed[-1]['entries']['bus'], served=3)
        self.energies(Scene(self.db, name).state('buses'), S=2)
        self.assertTrue(audit(self.db, name)['ok'])

    def test_calm_reset_stale_generation_nonzero_piston_and_lock_guard(self):
        fixtures = CASES['relief-recovery']
        self.run_fixtures(fixtures[:3])
        name = fixtures[0]['input']['scene_id']

        def wave(tick, version, h):
            return write(self.db, 'joint step', dict(scene_id=name, tick=tick, request_id=f'w{tick}',
                         sample_id=f'w{tick}', expected_version=version, h=h, F=10000, g=1))

        for tick, h, calm in ((1, -6, 0), (2, 1, 1), (3, 2, 0), (4, 0, 1), (5, 1, 2), (6, 0, 2)):
            result = wave(tick, tick+2, h)
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['entries']['heave']['after']['calm'], calm)
            self.assertEqual(result['entries']['pump']['after']['x'], 2)
        for gen, code in ((0, 'PARK_GENERATION_MISMATCH'), (1, 'HYDRAULIC_LOCKED')):
            result = write(self.db, 'float resume', dict(scene_id=name, request_id=f'p{gen}',
                           expected_version=9, generation=gen))
            self.assertEqual(result['code'], code)
        self.assertEqual(Scene(self.db, name).state('floats')['z'], 3)
