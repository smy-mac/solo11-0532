"""Half-tick scheduling: hand-calculable surge, explicit choice and fault surveys."""
from wave_energy.audit import audit
from wave_energy.service import preview, show, write
from wave_energy.store import Scene
from wave_energy.values import exact

from tests.support import DatabaseCase


SURGE = {'h': 1, 'F': 6000}


def config(v=2, interval='half'):
    return {
        'float': {'Z': 2, 's': 2, 'K': 2, 'H': 2, 'C': 0, 'z': 0},
        'hydraulic': {'L': 2, 'M': 2, 'V0': 10, 'Pa': 100, 'P0': 2, 'k': 2,
                      'x': 0, 'v': v, 'V': 10, 'Imax': '0.5', 'eta': 1,
                      'interval': interval},
        'bus': {'Smax': 4, 'S': 3, 'critical': 2, 'ordinary': 0},
    }


class HalfTickTests(DatabaseCase):
    def create(self, name, v=2, interval='half'):
        data = dict(scene_id=name, request_id='r0', expected_version=0,
                    config=config(v, interval))
        result = write(self.db, 'joint create', data)
        self.assertTrue(result['ok'], result)
        return result

    def step(self, name, tick, version, request, sample, h, F, g, allocation=None):
        data = dict(scene_id=name, request_id=request, expected_version=version,
                    tick=tick, sample_id=sample, h=h, F=F, g=g)
        if allocation is not None:
            data['allocation'] = allocation
        return write(self.db, 'joint step', data)

    def survey(self, name, v=2, relief=False):
        self.create(name, v)
        if relief:
            fault = write(self.db, 'hydraulic fault', dict(
                scene_id=name, request_id='fault', expected_version=1,
                valve='RELIEF_STUCK'))
            self.assertTrue(fault['ok'], fault)
        return preview(self.db, name, dict(tick=0, sample_id='w0', **SURGE, g=1))

    def test_default_keeps_hydraulic_storage(self):
        survey = self.survey('choice/default')
        self.assertEqual(survey['default'], {'g1': 1, 'g2': 0})
        self.assertEqual([a['g1'] for a in survey['allocations']], [1, 0])
        first, second = survey['allocations']
        self.energies(first['generation'][0], G=5, D=5)
        self.energies(first['bus'][0], spill=2)
        self.energies(first['inventory']['tank'], v=2, E=8)
        self.energies(first['inventory']['bus'], S=2)
        self.energies(second['generation'][1], G=5, D=5)
        self.energies(second['generation'][0], G=0)
        self.energies(second['pump'], relief=6)
        self.energies(second['inventory']['tank'], v=1, E=3)
        self.energies(second['inventory']['bus'], S=4)

    def test_storage_preference_selects_second_choice(self):
        survey = self.survey('choice/bus')
        first, second = survey['allocations']
        self.energies(first['inventory']['bus'], S=2)
        self.energies(second['inventory']['bus'], S=4)
        self.assertLess(exact(second['inventory']['tank']['E']),
                        exact(first['inventory']['tank']['E']))
        # Neither row dominates the other: each retains a different store.
        self.assertEqual(len(survey['allocations']), 2)

    def test_explicit_choice_commits_both_allocations_and_next_tick_differs(self):
        names = {'first': (1, 0), 'second': (0, 1)}
        for label, (g1, g2) in names.items():
            name = f'choice/{label}'
            self.create(name)
            committed = self.step(name, 0, 1, 's0', 'w0', 1, 6000, 1, {'g1': g1, 'g2': g2})
            self.assertTrue(committed['ok'], committed)
            self.assertEqual(committed['allocation'], {'g1': g1, 'g2': g2})
            self.assertEqual(committed['next_tick'], 1)
            entries = committed['entries']
            self.energies(entries['balance'], input=17, output=17)
            second = self.step(name, 1, 2, 's1', 'w1', 1, 0, 0)
            self.assertTrue(second['ok'], second)
            scene = Scene(self.db, name)
            supply = scene.records('supply_entries')[-1]['payload']['halves']
            if label == 'first':
                self.assertEqual([h['critical']['mode'] for h in supply], ['ON', 'CUT'])
            else:
                self.assertEqual([h['critical']['mode'] for h in supply], ['ON', 'ON'])
            self.assertTrue(audit(self.db, name)['ok'])

    def test_replayed_request_reports_executed_allocation(self):
        name = 'replay/half'
        self.create(name)
        self.step(name, 0, 1, 's0', 'w0', 1, 6000, 1, {'g1': 0, 'g2': 1})
        shown = show(self.db, 'joint', name, request='s0')
        self.assertEqual(shown['executed']['allocation'], {'g1': 0, 'g2': 1})
        self.assertEqual(shown['executed']['interval'], 'half')
        self.assertEqual(len(shown['executed']['generation']), 2)
        history = show(self.db, 'joint', name, tick=0)['history']
        self.assertEqual(history['generation_entries'][0]['payload']['interval'], 'half')

    def test_rejects_unavailable_and_stale_allocations_without_fact(self):
        name = 'guard/half'
        self.create(name)
        for index, allocation in enumerate(({'g1': 1, 'g2': 1}, {'g1': 2, 'g2': 0},
                                            {'g1': 1}, {'g1': True, 'g2': 0})):
            result = self.step(name, 0, 1, f'bad{index}', f'b{index}', 1, 6000, 1,
                               allocation)
            self.assertFalse(result['ok'], result)
            self.assertEqual(result['next_tick'], 0)
            self.assertEqual(result['code'], 'ALLOCATION_NOT_AVAILABLE'
                             if index < 2 else 'INVALID_FIELDS'
                             if index == 2 else 'INVALID_INTEGER')
        self.assertEqual(Scene(self.db, name).records('samples'), [])
        self.assertTrue(self.step(name, 0, 1, 'good', 'g0', 1, 6000, 1,
                                  {'g1': 0, 'g2': 1})['ok'])
        late = self.step(name, 0, 2, 'late', 'l0', 1, 6000, 1, {'g1': 1, 'g2': 0})
        self.assertEqual(late['code'], 'LATE_TICK')
        self.assertEqual(Scene(self.db, name).row['tick'], 1)

    def test_relief_stuck_only_first_choice_avoids_lockout(self):
        survey = self.survey('fault/relief', relief=True)
        self.assertEqual(survey['default'], {'g1': 1, 'g2': 0})
        self.assertEqual([a['g1'] for a in survey['allocations']], [1])
        row = survey['allocations'][0]
        self.assertEqual(row['pump']['reason'], 'ACCEPTED')
        self.energies(row['generation'][1], G=0)
        self.assertEqual(row['inventory']['tank']['v'], 2)
        self.assertEqual([h['critical']['mode'] for h in row['supply']], ['ON', 'ON'])
        committed = self.step('fault/relief', 0, 2, 's0', 'w0', 1, 6000, 1)
        self.assertTrue(committed['ok'], committed)
        scene = Scene(self.db, 'fault/relief')
        self.assertEqual((scene.state('cylinders')['locked'],
                          scene.state('cylinders')['lock_generation']), (False, 0))
        self.assertTrue(audit(self.db, 'fault/relief')['ok'])

    def test_empty_tank_only_second_choice_supplies_both_halves(self):
        survey = self.survey('fault/empty', v=0)
        self.assertEqual(survey['default'], {'g1': 0, 'g2': 1})
        self.assertEqual([a['g1'] for a in survey['allocations']], [0])
        row = survey['allocations'][0]
        self.energies(row['generation'][0], G=0)
        self.energies(row['generation'][1], G=3, D=3)
        self.assertEqual([h['critical']['mode'] for h in row['supply']], ['ON', 'ON'])
        committed = self.step('fault/empty', 0, 1, 's0', 'w0', 1, 6000, 1)
        self.assertTrue(committed['ok'], committed)
        self.assertEqual([h['critical']['mode'] for h in
                          committed['entries']['supply']['halves']], ['ON', 'ON'])
        self.energies(committed['entries']['generation']['halves'][1], G=3)
        self.assertTrue(audit(self.db, 'fault/empty')['ok'])

    def test_whole_tick_scene_rejects_half_tick_request(self):
        name = 'guard/whole'
        self.create(name, interval='whole')
        self.assertEqual(preview(self.db, name, dict(tick=0, sample_id='w0',
                                                     **SURGE, g=1))['code'],
                         'HALF_TICK_NOT_ENABLED')
        result = self.step(name, 0, 1, 's0', 'w0', 1, 6000, 1, {'g1': 1, 'g2': 0})
        self.assertEqual(result['code'], 'HALF_TICK_NOT_ENABLED')
        allowed = self.step(name, 0, 1, 'ok', 'w0', 1, 6000, 1)
        self.assertTrue(allowed['ok'], allowed)
        self.assertEqual(Scene(self.db, name).row['tick'], 1)
