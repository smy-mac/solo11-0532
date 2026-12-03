from wave_energy.audit import audit
from wave_energy.service import write
from wave_energy.store import Scene
from wave_energy.values import parse

from tests.support import DatabaseCase


class BenchTests(DatabaseCase):
    def run_bench(self, mode, branch):
        fixtures = self.bench(mode, branch)
        results = self.run_fixtures(fixtures)
        return Scene(self.db, fixtures[0]['input']['scene_id']), results

    def test_float_bench_slack_rejection_and_external_sink(self):
        normal, results = self.run_bench('float', 'normal')
        self.energies(results[1]['entries']['heave'], A='19.5', external_sink='19.5')
        self.energies(results[2]['entries']['heave'], A='20.5')
        self.assertEqual(normal.state('moorings')['mode'], 'SLACK')
        failed, results = self.run_bench('float', 'recovery')
        self.assertEqual(results[1]['next_tick'], 0)
        self.assertEqual(failed.records('samples')[0]['payload']['F'], 10000)
        self.assertEqual(len(failed.records('heave_frames')), 2)

    def test_hydraulic_bench_exact_pump_and_inlet_slip(self):
        state, normal = self.run_bench('hydraulic', 'normal')
        self.energies(normal[1]['entries']['pump']['tank_pumped'], E=8)
        self.energies(normal[1]['entries']['generation'], G=5)
        self.assertEqual(state.records('samples')[0]['payload']['source'], 'synthetic cylinder rig')
        state, failed = self.run_bench('hydraulic', 'recovery')
        self.energies(failed[2]['entries']['generation'], G=0)
        self.energies(failed[2]['entries']['pump'], B=0, mechanical=8)
        self.assertEqual(failed[2]['entries']['pump']['after']['x'], 2)
        self.energies(failed[-1]['entries']['generation'], G=5)
        self.assertEqual(state.state('cylinders')['valve'], 'HEALTHY')

    def test_bus_bench_priority_rearm_and_overflow(self):
        _, normal = self.run_bench('bus', 'normal')
        self.energies(normal[1]['entries']['bus'], served=5)
        state, failed = self.run_bench('bus', 'recovery')
        self.energies(failed[1]['entries']['supply']['critical'], served=2)
        self.energies(failed[1]['entries']['supply']['ordinary'], served=0, unmet=3)
        self.assertEqual(failed[1]['entries']['supply']['ordinary']['after'], 'CUT')
        self.energies(failed[3]['entries']['bus']['after'], S=6)
        self.energies(failed[4], required=5)
        self.energies(state.state('buses'), S=3)
        step = dict(scene_id=state.name, request_id='overflow', expected_version=5,
                    tick=3, sample_id='overflow', source='rig', G=100)
        result = write(self.db, 'bus step', step)
        self.energies(result['entries']['bus'], spill=88, served=5)
        self.energies(state.state('buses'), S=10)
        self.assertTrue(audit(self.db)['ok'])

    def test_fractional_budget_discrete_admission_and_conversion_loss(self):
        fixtures = self.bench('hydraulic')
        c = fixtures[0]['input']['config']['hydraulic']
        c.update(eta='0.5', Imax='0.3')
        self.assertTrue(self.apply(fixtures[0])['ok'])
        first = fixtures[1]['input']
        result = write(self.db, 'hydraulic step', dict(first, A='7.999999'))
        self.energies(result['entries']['pump'], n=1, r=0, B=3, mechanical='4.999999')
        self.energies(result['entries']['generation'], m=1, G='1.5', loss='1.5', current='0.3')
        self.energies(result['entries']['generation']['tank_after'], v=0, pressure=102, E=0)

    def test_inlet_fault_can_generate_from_inventory_and_zero_current_retains_it(self):
        for name, current, expected_m, expected_E in (('stored', 1, 1, 3), ('zero-current', 0, 0, 8)):
            with self.subTest(name=name):
                create, step, *_ = self.bench('hydraulic')
                create['input']['scene_id'] = name
                create['input']['config']['hydraulic'].update(v=2, Imax=current)
                self.assertTrue(self.apply(create)['ok'])
                fault = write(self.db, 'hydraulic fault', dict(scene_id=name, request_id='fault',
                              expected_version=1, valve='INLET_STUCK'))
                self.assertTrue(fault['ok'])
                data = dict(step['input'], scene_id=name, expected_version=2, g=2)
                entry = write(self.db, 'hydraulic step', data)['entries']
                self.energies(entry['pump'], a=0, relief=0, mechanical=8)
                self.energies(entry['generation'], m=expected_m)
                self.energies(Scene(self.db, name).state('accumulators'), E=expected_E)

    def test_validation_bounds_and_json_types(self):
        for text in ('{"x":1,"x":2}', '{"x":1.0}', '{"x":1e0}', '{"x":NaN}', '{"x":Infinity}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse(text)
        fixture, step, _ = self.bench('float')
        for index, (key, value) in enumerate((('Z', 0), ('Z', 1001), ('C', 6), ('K', '0'),
                                               ('K', '1.0000001'), ('z', 6), ('z', True))):
            c = dict(fixture['input']['config']['float'], **{key: value})
            result = write(self.db, 'float create', dict(fixture['input'], request_id=f'er{index}',
                                                        config={'float': c}))
            self.assertFalse(result['ok'], result)
        self.assertTrue(self.apply(fixture)['ok'])
        raw = step['input']
        for index, fields in enumerate((dict(h=True), dict(h=-1001), dict(F=10**6+1),
                                        dict(tick=10000), dict(F=-1))):
            result = write(self.db, 'float step', dict(raw, request_id=f's{index}', **fields))
            self.assertFalse(result['ok'], result)
            self.assertEqual(result['next_tick'], 0)
        self.assertTrue(write(self.db, 'float step', dict(raw, h=-1000, F=-10**6))['ok'])
