import json

from wave_energy.audit import audit
from wave_energy.service import show, write
from wave_energy.store import Scene

from tests.support import DatabaseCase

TRIAL = {
    'float': {'Z': 5, 's': 1, 'K': 1000, 'H': 6, 'C': 1, 'z': 0},
    'hydraulic': {'L': 2, 'M': 3, 'V0': 10, 'Pa': 100, 'P0': '0.5', 'k': 3,
                  'x': 0, 'v': 3, 'V': 10, 'Imax': 1, 'eta': 1},
    'bus': {'Smax': 3, 'S': 0, 'critical': 2, 'ordinary': 1,
            'close_critical': 1, 'close_ordinary': 1},
}
FORECAST = [dict(h=0, F=0, g=0), dict(h=0, F=0, g=1), dict(h=0, F=0, g=1)]


class TrialCloseTests(DatabaseCase):
    def create(self, name='trial', config=None):
        payload = dict(scene_id=name, request_id='c', expected_version=0,
                       config=json.loads(json.dumps(config or TRIAL)))
        result = write(self.db, 'joint create', payload)
        self.assertTrue(result['ok'], result)
        return name

    def tick(self, name, tick, version, g, trial=None, request=None, h=0, F=0):
        data = dict(scene_id=name, request_id=request or f's{tick}', expected_version=version,
                    tick=tick, sample_id=request or f's{tick}', h=h, F=F, g=g)
        if trial is not None:
            data['g_trial'] = trial
        return write(self.db, 'joint step', data)

    def prepped(self, name='trial', config=None):
        """Two baseline ticks: both groups CUT, bus at 3 J, 2 L of oil."""
        name = self.create(name, config)
        first = self.tick(name, 0, 1, 0)
        self.assertTrue(first['ok'], first)
        second = self.tick(name, 1, 2, 1)
        self.assertTrue(second['ok'], second)
        self.energies(second['entries']['generation'], G=8)
        self.energies(second['entries']['bus'], spill=5)
        self.energies(second['entries']['bus']['after'], S=3)
        self.assertEqual(second['entries']['supply']['critical']['after'], 'CUT')
        self.assertEqual(second['entries']['supply']['ordinary']['after'], 'CUT')
        self.assertEqual(Scene(self.db, name).state('accumulators')['v'], 2)
        return name, 3

    def plan(self, name, version, forecast=FORECAST, preference=None, horizon=None,
             request='plan'):
        data = dict(scene_id=name, request_id=request, expected_version=version,
                    forecast=forecast)
        if preference is not None:
            data['preference'] = preference
        if horizon is not None:
            data['horizon'] = horizon
        return write(self.db, 'joint plan', data)

    def test_registration_is_optional_and_trial_dimensions(self):
        legacy = dict(scene_id='legacy', request_id='c', expected_version=0,
                      config={'float': TRIAL['float'], 'hydraulic': TRIAL['hydraulic'],
                              'bus': {'Smax': 3, 'S': 0, 'critical': 2, 'ordinary': 1}})
        self.assertTrue(write(self.db, 'joint create', legacy)['ok'])
        self.assertTrue(Scene(self.db, 'legacy').state('buses')['close'] ==
                        {'critical': ['0', '1'], 'ordinary': ['0', '1']})
        name, _ = self.prepped()
        result = self.tick(name, 2, 3, 0, trial='ordinary')
        self.assertEqual(result['code'], 'CRITICAL_NOT_ON')
        result = self.tick(name, 2, 3, 0, trial='sideways', request='new')
        self.assertEqual(result['code'], 'UNKNOWN_TRIAL')
        result = self.tick(name, 2, 3, 0, request='fine')
        self.assertTrue(result['ok'])

    def test_unregistered_contactor_is_unavailable(self):
        name = self.create('plain', {'float': TRIAL['float'],
                                     'hydraulic': TRIAL['hydraulic'],
                                     'bus': {'Smax': 3, 'S': 2, 'critical': 2,
                                             'ordinary': 0}})
        self.tick(name, 0, 1, 2, request='warm')
        result = self.tick(name, 1, 2, 0, trial='critical', request='unregistered')
        self.assertEqual(result['code'], 'TRIAL_UNAVAILABLE')

    def test_plan_prefers_early_critical_or_whole_bus(self):
        name, version = self.prepped()
        early = self.plan(name, version, preference='critical_first')
        self.assertTrue(early['ok'], early)
        self.assertTrue(early['feasible'])
        self.assertEqual(early['trial_action'], 'critical')
        self.assertEqual([record['action'] for record in early['plan']],
                         ['critical', 'wait', 'ordinary'])
        self.assertEqual([record['tick'] for record in early['plan']], [2, 3, 4])
        self.energies(early['plan'][0], attempted='1')
        self.assertEqual(early['plan'][0]['picked_up'], ['critical'])
        self.energies(early['plan'][0], bus_after=0)
        self.energies(early['plan'][1], G=5, bus_after=3)
        self.energies(early['plan'][2], G=2, attempted=1, bus_after=1)
        self.assertEqual(early['plan'][2]['picked_up'], ['ordinary'])
        whole = self.plan(name, version, preference='bus_first', request='whole')
        self.assertEqual([record['action'] for record in whole['plan']],
                         ['wait', 'both', 'wait'])
        self.energies(whole['plan'][0], bus_after=3)
        self.energies(whole['plan'][1], attempted=2, G=5, bus_after=3)
        self.assertEqual(whole['plan'][1]['picked_up'], ['critical', 'ordinary'])
        self.energies(whole['plan'][2], G=2, bus_after=2)
        self.assertEqual(early['recovered'], ['critical', 'ordinary'])
        self.assertEqual(whole['recovered'], ['critical', 'ordinary'])
        self.assertEqual(early['deadline_tick'], 4)
        self.assertEqual(whole['deadline_tick'], 4)

    def test_plan_bus_first_only_when_deadline_forces_it(self):
        name, version = self.prepped()
        short = self.plan(name, version, preference='bus_first', horizon=2, request='short')
        self.assertTrue(short['feasible'])
        self.assertEqual(short['trial_tick'], 3)
        self.assertEqual(short['trial_action'], 'both')
        self.assertEqual([record['action'] for record in short['plan']], ['wait', 'both'])

    def test_plan_reports_deadline_impossible_and_is_read_only(self):
        name, version = self.prepped()
        before = show(self.db, 'joint', name)
        impossible = self.plan(name, version, horizon=1, request='impossible')
        self.assertTrue(impossible['ok'])
        self.assertFalse(impossible['feasible'])
        self.assertEqual(impossible['trial_action'], 'wait')
        after = show(self.db, 'joint', name)
        self.assertEqual((after['version'], after['next_tick'],
                          after['state']['buses'], after['state']['ordinary_loads']),
                         (before['version'], before['next_tick'],
                          before['state']['buses'], before['state']['ordinary_loads']))
        self.assertEqual(after['history']['samples'], before['history']['samples'])
        self.assertTrue(audit(self.db, name)['ok'])

    def test_plan_does_not_borrow_the_forecast_as_generation_proof(self):
        name, version = self.prepped()
        # The last tick of this schedule would need 4 J at the opening store:
        # 2 J contactors plus the 2 J critical group already on.  The forecast
        # says g=1 generates 5 J, but the close is due before generation.
        later = self.plan(name, version, preference='bus_first', horizon=1)
        self.assertFalse(later['feasible'])

    def test_trial_rejection_at_opening_and_no_clock_change(self):
        name, version = self.prepped('thin', {'float': TRIAL['float'],
                                             'hydraulic': TRIAL['hydraulic'],
                                             'bus': {'Smax': 3, 'S': 0, 'critical': 2,
                                                     'ordinary': 1, 'close_critical': 2,
                                                     'close_ordinary': 2}})
        # Closing both costs 4 J but the opening store only holds 3 J: the
        # generation reported for this very tick cannot pay for it in advance.
        result = self.tick(name, 2, version, 4, trial='both', request='thin-close')
        self.assertEqual(result['code'], 'INSUFFICIENT_CLOSING_ENERGY')
        self.assertEqual(result['required'], ['4', '1'])
        self.assertEqual(result['available'], ['3', '1'])
        scene = Scene(self.db, name)
        self.assertEqual((scene.row['version'], scene.row['tick']), (3, 2))
        self.assertEqual([row['tick'] for row in scene.records('samples')], [0, 1])
        retry = self.tick(name, 2, version, 4, request='retry')
        self.assertTrue(retry['ok'], retry)
        self.assertTrue(audit(self.db, name)['ok'])

    def test_failed_trial_still_books_pickup_and_advances(self):
        name, version = self.prepped()
        result = self.tick(name, 2, version, 0)          # wait one tick
        self.assertTrue(result['ok'], result)
        self.energies(result['entries']['bus']['after'], S=3)
        close = self.tick(name, 3, 4, 0, trial='both')  # both at g=0
        self.assertTrue(close['ok'], close)
        entries = close['entries']
        self.energies(entries['bus'], attempted=2)
        self.energies(entries['bus']['after'], S=1)
        self.assertEqual(entries['supply']['critical']['after'], 'CUT')
        self.assertEqual(entries['supply']['critical']['reason'], 'INSUFFICIENT_ENERGY')
        self.assertEqual(entries['supply']['ordinary']['after'], 'CUT')
        self.assertEqual(entries['trial']['picked_up'], [])
        self.assertEqual(entries['trial']['attempted'], ['2', '1'])
        self.assertEqual(close['next_tick'], 4)
        scene = Scene(self.db, name)
        self.energies(scene.state('buses'), S=1)
        self.assertEqual(scene.state('accumulators')['v'], 2)
        self.energies(entries['balance'], input='10', output='10')
        self.assertTrue(audit(self.db, name)['ok'])

    def test_failed_trial_pickup_is_not_resendable_and_rearm_refuses(self):
        name, version = self.prepped()
        self.tick(name, 2, version, 0)
        close = self.tick(name, 3, 4, 0, trial='both')
        replay = self.tick(name, 3, 4, 0, trial='both')
        self.assertEqual(replay, close)
        self.db.close()
        self.db = self.open()
        self.addCleanup(self.db.close)
        armed = write(self.db, 'bus rearm', dict(scene_id=name, request_id='rearm',
                                                expected_version=5, load='critical'))
        self.assertEqual(armed['code'], 'INSUFFICIENT_RESERVE')
        self.energies(armed, required=2, available=1)
        resumed = self.tick(name, 4, 5, 1)
        self.assertTrue(resumed['ok'], resumed)
        self.energies(resumed['entries']['generation'], G=5)
        self.energies(resumed['entries']['bus']['after'], S=3)
        self.assertEqual(resumed['entries']['supply']['critical']['after'], 'CUT')
        self.assertEqual(resumed['entries']['supply']['ordinary']['after'], 'CUT')
        self.assertTrue(audit(self.db, name)['ok'])

    def test_successful_simultaneous_trial_and_followon_supply(self):
        name, version = self.prepped()
        self.tick(name, 2, version, 0)
        both = self.tick(name, 3, 4, 1, trial='both')
        self.assertEqual(both['entries']['supply']['critical']['reason'], 'TRIAL_CLOSED')
        self.assertEqual(both['entries']['supply']['ordinary']['reason'], 'TRIAL_CLOSED')
        self.energies(both['entries']['bus'], attempted=2, served=3)
        self.energies(both['entries']['bus']['after'], S=3)
        self.assertEqual(both['entries']['trial']['picked_up'], ['critical', 'ordinary'])
        follow = self.tick(name, 4, 5, 1)
        self.energies(follow['entries']['supply']['critical'], served=2)
        self.energies(follow['entries']['supply']['ordinary'], served=1)
        self.energies(follow['entries']['bus']['after'], S=2)
        self.assertEqual(follow['entries']['supply']['critical']['reason'], 'SUPPLIED')
        # A second trial request at the same accepted tick replays its receipt.
        self.assertEqual(self.tick(name, 3, 4, 1, trial='both'),
                         self.tick(name, 3, 4, 1, trial='both'))
        self.assertEqual(len(Scene(self.db, name).records('samples')), 5)
        self.assertTrue(audit(self.db, name)['ok'])

    def test_plan_rejects_schedules_whose_trial_close_fails(self):
        name, version = self.prepped()
        weak = [dict(h=0, F=0, g=0), dict(h=0, F=0, g=0), dict(h=0, F=0, g=0)]
        result = self.plan(name, version, forecast=weak, request='weak')
        self.assertFalse(result['feasible'])
        self.assertEqual(result['trial_action'], 'wait')
        failed = [attempt for attempt in result['attempts'] if not attempt['ok']]
        self.assertTrue(any(attempt['code'] == 'INSUFFICIENT_ENERGY' for attempt in failed))

    def test_plan_rejects_bad_options(self):
        name, version = self.prepped()
        too_long = [dict(h=0, F=0, g=0)] * 7
        self.assertEqual(self.plan(name, version, forecast=too_long)['code'],
                         'INVALID_FORECAST')
        self.assertEqual(self.plan(name, version, preference='tilt', request='bad-pref')['code'],
                         'INVALID_PREFERENCE')
        self.assertEqual(self.plan(name, version, horizon=4, request='bad-hop')['code'],
                         'INVALID_HORIZON')

    def test_cli_plan_is_read_only(self):
        from wave_energy.__main__ import dispatch
        name, version = self.prepped()
        result = dispatch(self.db, 'joint plan', data=dict(
            scene_id=name, request_id='cli-plan', expected_version=version,
            forecast=FORECAST, preference='bus_first'))
        self.assertTrue(result['valid'])
        self.assertEqual(result['trial_tick'], 3)
        self.assertEqual(result['trial_action'], 'both')
        self.assertEqual(self.db.execute(
            'SELECT COUNT(*) FROM receipts WHERE request_id=?', ('cli-plan',)).fetchone()[0], 0)
        self.assertEqual(Scene(self.db, name).row['tick'], 2)

    def test_non_joint_ticks_stay_on_the_original_rule(self):
        name, version = self.prepped()
        self.assertTrue(self.tick(name, 2, version, 1, request='normal')['ok'])
        result = write(self.db, 'joint step', dict(
            scene_id=name, request_id='weekend', expected_version=version + 1,
            tick=3, sample_id='weekend', h=0, F=0, g=0, g_trial='later'))
        self.assertEqual(result['code'], 'UNKNOWN_TRIAL')
        missing = write(self.db, 'float step', dict(
            scene_id=name, request_id='weekend2', expected_version=version + 1,
            tick=3, sample_id='weekend2', h=0, F=0))
        self.assertEqual(missing['code'], 'WRONG_STEP_OWNER')

    def test_audit_replays_trial_facts(self):
        name, version = self.prepped()
        self.plan(name, version, preference='critical_first', request='check')
        close = self.tick(name, 2, version, 0, trial='both')
        self.assertTrue(close['ok'], close)
        report = audit(self.db, name)
        self.assertTrue(report['ok'], report)
        facts = {fact['tick']: json.loads(fact['payload'])
                 for fact in self.db.execute(
                     "SELECT * FROM facts WHERE scene_id=? AND command='joint step'", (name,))}
        self.assertEqual(facts[2]['g_trial'], 'both')
        rows = Scene(self.db, name).records('trial_entries')
        self.assertEqual([row['tick'] for row in rows], [2])
        self.assertEqual(rows[0]['payload']['picked_up'], [])
        self.db.execute("UPDATE trial_entries SET payload=json_set(payload,'$.attempted',"
                        "json('[\"0\",\"1\"]')) WHERE scene_id=? AND tick=2", (name,))
        broken = audit(self.db, name)
        self.assertEqual((broken['code'], broken['object'], broken['tick']),
                         ('AUDIT_MISMATCH', 'trial_entries', 2))
