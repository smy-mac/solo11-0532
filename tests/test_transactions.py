import json
import sqlite3
import subprocess
import sys
import sysconfig
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import wave_energy
from wave_energy import electrical
from wave_energy.audit import audit
from wave_energy.service import show, write
from wave_energy.store import Scene

from tests.support import CASES, DatabaseCase


class TransactionTests(DatabaseCase):
    def test_replays_conflicts_late_clock_and_evidence_scope(self):
        create, step, rest = self.bench('float')
        self.assertTrue(self.apply(create)['ok'])
        raw = step['input']
        name = raw['scene_id']
        original = self.apply(step)
        self.assertEqual(original, write(self.db, 'float step', dict(reversed(list(raw.items())))))
        self.assertEqual(original, write(self.db, 'float step', dict(raw, request_id='alias', expected_version=0)))
        codes = (
            (dict(raw, F=9999), 'REQUEST_CONFLICT'),
            (dict(raw, request_id='conflict', F=9999), 'EVIDENCE_CONFLICT'),
            (dict(raw, request_id='version', sample_id='new', expected_version=1), 'VERSION_CONFLICT'),
            (dict(raw, request_id='late', sample_id='new', expected_version=2), 'LATE_TICK'),
            (dict(raw, request_id='skip', sample_id='new', expected_version=2, tick=2), 'SKIPPED_TICK'),
        )
        for data, code in codes:
            with self.subTest(code=code):
                result = write(self.db, 'float step', data)
                self.assertEqual(result['code'], code)
                self.assertEqual(write(self.db, 'float step', data), result)
        self.assertTrue(self.apply(rest)['ok'])
        self.assertEqual(show(self.db, 'float', name, request='skip')['receipt']['next_tick'], 1)
        self.assertEqual(len(Scene(self.db, name).records('samples')), 2)
        joint = CASES['inlet-normal'][0]
        self.assertTrue(self.apply(joint)['ok'])
        wrong = dict(raw, scene_id=joint['input']['scene_id'])
        self.assertEqual(write(self.db, 'float step', wrong)['code'], 'WRONG_STEP_OWNER')
        joint_input = dict(CASES['inlet-normal'][1]['input'], request_id='joint-injected', source='bench', G=5)
        self.assertEqual(write(self.db, 'joint step', joint_input)['code'], 'INVALID_FIELDS')

    def test_repair_evidence_alias_and_rejected_evidence_reuse(self):
        steps = CASES['inlet-recovery']
        self.run_fixtures(steps[:4])
        repair = steps[4]['input']
        result = write(self.db, 'hydraulic repair', dict(repair, evidence_id='bench-3'))
        self.assertTrue(result['ok'])
        replay = dict(repair, evidence_id='bench-3', request_id='fresh', expected_version=0)
        self.assertEqual(write(self.db, 'hydraulic repair', replay), result)
        self.assertEqual(write(self.db, 'hydraulic repair', dict(replay, request_id='changed', bench_passed=False))['code'],
                         'EVIDENCE_CONFLICT')
        self.assertEqual(write(self.db, 'hydraulic repair', dict(repair, request_id='repeat', expected_version=4))['code'],
                         'NO_ACTIVE_FAULT')

    def test_two_connections_racing_same_tick_commit_one(self):
        create, step = CASES['inlet-normal']
        self.assertTrue(self.apply(create)['ok'])
        barrier = Barrier(2)

        def compete(index):
            with closing(self.open()) as db:
                data = dict(step['input'], request_id=f'race-{index}', sample_id=f'race-{index}')
                barrier.wait(timeout=5)
                return write(db, step['command'], data)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, range(2)))
        self.assertEqual(sum(result['ok'] for result in results), 1)
        self.assertIn('VERSION_CONFLICT', [result.get('code') for result in results])
        scene = Scene(self.db, step['input']['scene_id'])
        self.assertEqual((scene.row['version'], scene.row['tick']), (2, 1))
        for table in ('samples', 'heave_frames', 'pump_entries', 'generation_entries', 'bus_entries', 'supply_entries'):
            self.assertEqual(len(scene.records(table)), 1)
        self.assertTrue(audit(self.db)['ok'])

    def test_restart_after_hydraulics_failure_and_audit_locates_tampering(self):
        create, step = CASES['relief-normal']
        self.assertTrue(self.apply(create)['ok'])
        name = step['input']['scene_id']

        def fail(phase):
            self.assertEqual(phase, 'after_hydraulic')
            self.assertEqual(len(Scene(self.db, name).records('pump_entries')), 1)
            self.assertEqual(Scene(self.db, name).records('bus_entries'), [])
            raise sqlite3.OperationalError('synthetic write interruption')

        result = write(self.db, step['command'], step['input'], checkpoint=fail)
        self.assertEqual(result['code'], 'STORAGE_ERROR')
        self.db.close()
        self.db = self.open()
        self.addCleanup(self.db.close)
        scene = Scene(self.db, name)
        self.assertEqual((scene.row['version'], scene.row['tick']), (1, 0))
        self.assertEqual(scene.state('cylinders')['x'], 0)
        self.assertEqual(scene.state('accumulators')['v'], 2)
        for table in ('samples', 'heave_frames', 'pump_entries', 'generation_entries', 'bus_entries', 'supply_entries'):
            self.assertEqual(scene.records(table), [])
        first = self.apply(step)
        self.assertTrue(first['ok'], first)
        self.energies(first['entries']['pump'], relief=12)
        self.assertEqual(self.apply(step), first)
        self.assertEqual(len(scene.records('pump_entries')), 1)
        self.assertTrue(audit(self.db)['ok'])
        self.db.execute("UPDATE pump_entries SET payload=json_set(payload,'$.r',0) WHERE scene_id=?", (name,))
        discrepancy = audit(self.db)
        self.assertEqual((discrepancy['code'], discrepancy['object'], discrepancy['tick']),
                         ('AUDIT_MISMATCH', 'pump_entries', 0))

    def test_joint_invariant_failure_discards_written_ledgers(self):
        create, step = CASES['relief-normal']
        self.assertTrue(self.apply(create)['ok'])
        original = electrical.step

        def unbalanced(*args):
            state, loads, ledger = original(*args)
            return state, loads, dict(ledger, spill=ledger['spill'] + 1)

        with patch('wave_energy.simulation.electrical.step', side_effect=unbalanced):
            failed = self.apply(step)
        self.assertEqual(failed['code'], 'INTERNAL_INVARIANT')
        scene = Scene(self.db, step['input']['scene_id'])
        self.assertEqual(scene.row['tick'], 0)
        self.assertEqual(scene.records('bus_entries'), [])
        self.assertEqual(scene.records('pump_entries'), [])
        self.assertTrue(self.apply(step)['ok'])

    def test_cli_import_help_demo_idempotency_and_audit(self):
        root = Path(__file__).resolve().parents[1]
        imported = Path(wave_energy.__file__).resolve()
        print(f'wave_energy.__file__={imported}')
        self.assertEqual(imported.parent, root / 'wave_energy')

        def cli(*args, code=0):
            result = subprocess.run([sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3'), '-B', '-m', 'wave_energy', '--db',
                                     str(self.path), *args], cwd=root, text=True, capture_output=True)
            self.assertEqual(result.returncode, code, result.stderr or result.stdout)
            return result.stdout

        self.assertIn('usage:', cli('--help'))
        self.assertEqual(json.loads(cli('init'))['schema_version'], 1)
        for kind in ('float', 'hydraulic', 'bus'):
            for verb in ('create', 'step'):
                self.assertTrue(json.loads(cli(kind, verb, '--input',
                                               str(root / 'fixtures' / f'{kind}-{verb}.json')))['ok'])
            self.assertEqual(json.loads(cli(kind, 'show', f'bench/{kind}/normal'))['next_tick'], 1)
        demo = json.loads(cli('demo'))
        self.assertEqual(len(demo['cases']), 8)
        self.assertEqual(demo, json.loads(cli('demo')))
        report = json.loads(cli('audit'))
        self.assertEqual(report['committed_facts'], 49)
        self.assertEqual(len(report['scenes']), 11)
