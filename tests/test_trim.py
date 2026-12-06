"""Regression tests for the instalment trim work order (移位工单).

The numeric acceptance cases are the worked examples from the task brief:

* a never-pumped device at ``z=0`` with ``Z=3, s=1, K=2000, H=4, C=0`` and
  ``L=1, x=0, M=2, v=0, P0=k=2``; target 1 mm, stops {1,2} mm, at most two
  moves and a 4 J winch budget; with ``min_margin=0`` the stable MIN_WORK
  query recommends the direct 0->1 route (3 J, ``x=1, v=1``) while the crew
  may instead run the 0->2->1 detour (4 J, ``x=0, v=1``, 1 J dissipated on
  the return);
* with ``min_margin=1`` the direct first step is rejected (no completion with
  the remaining move) and only the raise-then-return route finishes;
* after a storm plus two calm beats the order opens on a PARKED float; a
  database reopen mid-order still shows 4 J spent and 1 J stored in the cable,
  and the stale calm certificate no longer permits ``float resume``;
* two legally handed-over and re-navigated books receive the same
  ``h=2, F=6000, g=0`` beat and settle different pumping (direct: no positive
  stroke, tank stays 1 L; detour: pumps 1 L, tank reaches 2 L), while the
  cable increment is exactly 1 J and 5 J is handed to hydraulics.
"""
import json
import subprocess
import sys
import sysconfig
from pathlib import Path

from wave_energy import trim
from wave_energy.audit import audit
from wave_energy.service import show, trim_query, write
from wave_energy.store import Scene
from wave_energy.values import exact

from tests.support import CASES, DatabaseCase

ROOT = Path(__file__).resolve().parents[1]

TRIM_FLOAT = {"Z": 3, "s": 1, "K": 2000, "H": 4, "C": 0, "z": 0}
TRIM_HYD = {"L": 1, "M": 2, "V0": 10, "Pa": 100, "P0": 2, "k": 2,
            "x": 0, "v": 0, "V": 5, "Imax": 1, "eta": 1}
TRIM_BUS = {"Smax": 10, "S": 0, "critical": 1, "ordinary": 0}


def joint_config(hyd=None, fl=None, bus=None):
    return {"float": dict(fl or TRIM_FLOAT),
            "hydraulic": dict(hyd or TRIM_HYD),
            "bus": dict(bus or TRIM_BUS)}


def order_data(name, request, version, **over):
    data = {"scene_id": name, "request_id": request, "expected_version": version,
            "target": 1, "stops": [1, 2], "max_moves": 2, "budget": 4,
            "min_margin": 0}
    data.update(over)
    return data


class TrimWorkflowTests(DatabaseCase):
    # -- helpers -----------------------------------------------------------

    def energies_value(self, value):
        return exact(value)

    def create_book(self, name, config=None, request=None):
        result = write(self.db, 'joint create', {
            "scene_id": name, "request_id": request or f"{name}/create",
            "expected_version": 0, "config": config or joint_config()})
        self.assertTrue(result['ok'], result)
        return result

    def wave(self, name, tick, version, h, force, g, request, sample):
        return write(self.db, 'joint step', {
            "scene_id": name, "request_id": request, "expected_version": version,
            "tick": tick, "sample_id": sample, "h": h, "F": force, "g": g})

    def storm_and_two_calms(self, name, start_version=1):
        """Tick 0 storm (h=H=4), ticks 1-2 calm (h=C=0). Ends at version 4."""
        storm = self.wave(name, 0, start_version, 4, 0, 0, f"{name}/storm", f"{name}-s0")
        self.assertTrue(storm['ok'], storm)
        self.assertEqual(storm['entries']['heave']['after']['mode'], 'PARKED')
        self.assertEqual(storm['entries']['heave']['after']['calm'], 0)
        calm1 = self.wave(name, 1, start_version + 1, 0, 0, 0,
                          f"{name}/calm1", f"{name}-s1")
        self.assertTrue(calm1['ok'], calm1)
        self.assertEqual(calm1['entries']['heave']['after']['calm'], 1)
        calm2 = self.wave(name, 2, start_version + 2, 0, 0, 0,
                          f"{name}/calm2", f"{name}-s2")
        self.assertTrue(calm2['ok'], calm2)
        self.assertEqual(calm2['entries']['heave']['after']['calm'], 2)
        return start_version + 3

    def open_order(self, name, version, request=None, **over):
        result = write(self.db, 'joint trim-open',
                       order_data(name, request or f"{name}/open", version, **over))
        self.assertTrue(result['ok'], result)
        return result

    def move(self, name, version, to, request):
        return write(self.db, 'joint trim-move', {
            "scene_id": name, "request_id": request, "expected_version": version,
            "to": to})

    def close(self, name, version, request=None):
        return write(self.db, 'joint trim-close', {
            "scene_id": name, "request_id": request or f"{name}/close",
            "expected_version": version})

    def reopen(self):
        self.db.close()
        self.db = self.open()
        self.addCleanup(self.db.close)

    # -- route selection + alternative execution + reopen + handover ------

    def test_min_work_recommendation_detour_alternative_reopen_and_close(self):
        name = 'trim/route'
        self.create_book(name)
        version = self.storm_and_two_calms(name)
        self.assertEqual(version, 4)
        scene = Scene(self.db, name)
        self.assertEqual((scene.state('floats')['z'], scene.state('cylinders')['x'],
                          scene.state('accumulators')['v']), (0, 0, 0))

        opened = self.open_order(name, version)
        self.assertEqual(opened['order_id'], 'trim-1')
        plan = opened['plan']
        self.assertEqual(plan['basis'], trim.BASIS_MIN_WORK)
        self.assertTrue(plan['feasible'])
        # Stable basis picks the labour-saving direct route.
        recommended = plan['recommendation']
        self.assertEqual(recommended['sequence'], [1])
        self.assertEqual(self.energies_value(recommended['work']), 3)
        self.assertEqual(recommended['margin'], 0)
        self.assertEqual(recommended['end'], {'z': 1, 'x': 1, 'v': 1})
        ranked = [(list(r['sequence']), self.energies_value(r['work']), r['margin'])
                  for r in plan['routes']]
        self.assertIn(([1], 3, 0), ranked)
        self.assertIn(([2, 1], 4, 1), ranked)
        # The read-only query surface reports the same selected route.
        queried = trim_query(self.db, {'scene_id': name})
        self.assertTrue(queried['ok'], queried)
        self.assertEqual(queried['plan']['recommendation']['sequence'], [1])
        self.assertEqual(show(self.db, 'joint', name)['trim']['plan']
                         ['recommendation']['sequence'], [1])

        # The crew may actually run the other qualified route: raise to 2 mm.
        first = self.move(name, 5, 2, f'{name}/move-2')
        self.assertTrue(first['ok'], first)
        frame = first['move']
        self.energies(frame, work=4, dU=1, dE=3, dissipation=0)
        self.assertEqual((frame['q'], frame['n'], frame['a'], frame['r']), (1, 1, 1, 0))
        self.assertEqual((frame['z_after'], frame['x_after'], frame['v_after']), (2, 1, 1))
        self.energies(frame['cable_after'], U=1, tension=2000)
        self.assertEqual(first['calm_before'], 2)
        self.assertEqual(first['calm_after'], 0)
        self.energies(first['usage'], work=4, dissipation=0)

        # Close and reopen the database: all trim facts survive and the query
        # continues from the actual ledger.
        self.reopen()
        view = show(self.db, 'joint', name)['trim']
        self.assertEqual(view['status'], 'ACTIVE')
        self.energies(view['usage'], work=4, dissipation=0)
        self.assertEqual(view['usage']['moves'], 1)
        self.energies(view['current'], cable_U=1)
        self.assertEqual((view['current']['z'], view['current']['x'],
                          view['current']['v'], view['current']['margin']), (2, 1, 1, 0))
        continuation = view['plan']['recommendation']
        self.assertEqual(continuation['sequence'], [1])
        self.assertEqual(self.energies_value(continuation['work']), 0)
        self.assertEqual(continuation['margin'], 1)
        self.assertEqual(self.energies_value(continuation['total_work']), 4)

        # The stale two-calm certificate from before the order no longer works.
        stale_resume = write(self.db, 'float resume', {
            "scene_id": name, "request_id": f"{name}/resume-stale",
            "expected_version": 6, "generation": 1})
        self.assertEqual(stale_resume['code'], 'NOT_READY_TO_RESUME')
        self.assertEqual(stale_resume['calm'], 0)
        self.assertEqual(stale_resume['mode'], 'PARKED')

        # Report the return to the target; the cable releases 1 J, dissipated.
        back = self.move(name, 6, 1, f'{name}/move-1')
        self.assertTrue(back['ok'], back)
        self.energies(back['move'], work=0, dissipation=1, dU=-1, dE=0)
        self.assertEqual((back['move']['z_after'], back['move']['x_after'],
                          back['move']['v_after']), (1, 0, 1))
        self.energies(back['move']['cable_after'], U=0)

        # Repeating the already admitted move with the same request returns
        # the original receipt and posts no second move.
        repeat = self.move(name, 6, 1, f'{name}/move-1')
        self.assertEqual(repeat, back)
        self.assertEqual(len(Scene(self.db, name).records('trim_moves')), 2)

        handed = self.close(name, 7)
        self.assertTrue(handed['ok'], handed)
        handover = handed['handover']
        self.assertEqual(handover['status'], 'CLOSED')
        self.assertEqual((handover['target'], handover['z'], handover['x'],
                          handover['v'], handover['margin'], handover['min_margin']),
                         (1, 1, 0, 1, 1, 0))
        self.energies(handover, work_used=4, dissipation_total=1)
        self.assertEqual(handover['moves_used'], 2)
        self.assertTrue(audit(self.db, name)['ok'])

    # -- min margin one: direct step dead-ends, detour completes ------------

    def test_min_margin_one_rejects_direct_step_and_detour_finishes(self):
        name = 'trim/margin-one'
        self.create_book(name)
        self.storm_and_two_calms(name)
        opened = self.open_order(name, 4, min_margin=1)
        routes = opened['plan']['routes']
        self.assertEqual([r['sequence'] for r in routes], [[2, 1]])
        recommended = opened['plan']['recommendation']
        self.assertEqual(recommended['sequence'], [2, 1])
        self.assertEqual(self.energies_value(recommended['work']), 4)
        self.assertEqual(recommended['margin'], 1)

        rejected = self.move(name, 5, 1, f'{name}/direct-first')
        self.assertFalse(rejected['ok'])
        self.assertEqual(rejected['code'], 'TRIM_NO_ROUTE')
        self.assertEqual(rejected['reason'], 'MOVE_LEAVES_NO_COMPLETION')
        # A failed move leaves no partial displacement or budget deduction.
        scene = Scene(self.db, name)
        self.assertEqual(scene.row['version'], 5)
        self.assertEqual(scene.records('trim_moves'), [])
        self.assertEqual((scene.state('floats')['z'], scene.state('floats')['calm']),
                         (0, 2))
        self.assertEqual((scene.state('cylinders')['x'],
                          scene.state('accumulators')['v']), (0, 0))
        # The query still offers the detour after the rejected report.
        view = show(self.db, 'joint', name)['trim']
        self.assertEqual(view['plan']['recommendation']['sequence'], [2, 1])

        self.assertTrue(self.move(name, 5, 2, f'{name}/up')['ok'])
        self.assertTrue(self.move(name, 6, 1, f'{name}/back')['ok'])
        handed = self.close(name, 7)
        self.assertTrue(handed['ok'], handed)
        self.assertEqual(handed['handover']['margin'], 1)
        self.assertEqual(handed['handover']['min_margin'], 1)
        self.assertTrue(audit(self.db, name)['ok'])

    # -- no route within budget / move cap ---------------------------------

    def test_no_route_reports_dead_end_and_posts_nothing(self):
        # Budget below the direct move's 3 J: query is infeasible and the
        # direct report is refused on budget before any state change.
        budget_name = 'trim/no-budget'
        self.create_book(budget_name)
        self.storm_and_two_calms(budget_name)
        opened = self.open_order(budget_name, 4, stops=[1], budget=2)
        self.assertFalse(opened['plan']['feasible'])
        self.assertIsNone(opened['plan']['recommendation'])
        self.assertEqual(opened['plan']['routes'], [])
        refused = self.move(budget_name, 5, 1, f'{budget_name}/move')
        self.assertEqual(refused['code'], 'TRIM_BUDGET_EXCEEDED')
        scene = Scene(self.db, budget_name)
        self.assertEqual(scene.records('trim_moves'), [])
        self.assertEqual(scene.state('cylinders')['x'], 0)

        # One move cannot both reach target 1 and preserve margin 1 via the
        # raised stop: the first report is a dead end under the move cap.
        cap_name = 'trim/no-moves'
        self.create_book(cap_name)
        self.storm_and_two_calms(cap_name)
        opened = self.open_order(cap_name, 4, max_moves=1, min_margin=1)
        self.assertFalse(opened['plan']['feasible'])
        for to, code in ((2, 'TRIM_NO_ROUTE'), (1, 'TRIM_NO_ROUTE')):
            refused = self.move(cap_name, 5, to, f'{cap_name}/to-{to}')
            self.assertEqual(refused['code'], code, refused)
        self.assertEqual(Scene(self.db, cap_name).records('trim_moves'), [])
        self.assertTrue(audit(self.db)['ok'])

    # -- valve / lock / tank room guards -----------------------------------

    def test_valve_fault_lockout_and_tank_room_block_moves(self):
        # Inlet-stuck valve blocks every move; repair restores admissibility.
        fault_name = 'trim/inlet-fault'
        self.create_book(fault_name)
        self.storm_and_two_calms(fault_name)
        self.open_order(fault_name, 4)
        fault = write(self.db, 'hydraulic fault', {
            "scene_id": fault_name, "request_id": f"{fault_name}/fault",
            "expected_version": 5, "valve": "INLET_STUCK"})
        self.assertTrue(fault['ok'], fault)
        blocked = self.move(fault_name, 6, 2, f'{fault_name}/move')
        self.assertEqual(blocked['code'], 'TRIM_VALVE_FAULT')
        repaired = write(self.db, 'hydraulic repair', {
            "scene_id": fault_name, "request_id": f"{fault_name}/repair",
            "expected_version": 6, "evidence_id": f"{fault_name}/evidence",
            "valve": "INLET_STUCK", "repair_generation": 1, "lock_generation": 0,
            "bench_passed": True})
        self.assertTrue(repaired['ok'], repaired)
        self.assertTrue(self.move(fault_name, 7, 2, f'{fault_name}/move-ok')['ok'])

        # A full accumulator cannot accept the full clamped cell: no relief.
        full_name = 'trim/full-tank'
        full_hyd = dict(TRIM_HYD, v=2)
        self.create_book(full_name, config=joint_config(hyd=full_hyd))
        self.storm_and_two_calms(full_name)
        opened = self.open_order(full_name, 4)
        self.assertFalse(opened['plan']['feasible'])
        blocked = self.move(full_name, 5, 1, f'{full_name}/move')
        self.assertEqual(blocked['code'], 'TRIM_TANK_ROOM')
        self.assertEqual(blocked['q'], 1)
        self.assertEqual(blocked['room'], 0)

        # A real RELIEF_STUCK lockout (from the production wave settlement)
        # leaves the cylinder locked; the trim guard refuses, then repair
        # with the matching generations admits the move.
        fixtures = CASES['relief-recovery']
        lock_name = fixtures[0]['input']['scene_id']
        for item in fixtures[:3]:
            result = write(self.db, item['command'], item['input'])
            self.assertTrue(result['ok'], result)
        locked_scene = Scene(self.db, lock_name)
        self.assertTrue(locked_scene.state('cylinders')['locked'])
        self.assertEqual(locked_scene.state('cylinders')['x'], 2)
        self.assertTrue(self.wave(lock_name, 1, 3, 6, 0, 0,
                                  f'{lock_name}/storm', 'trim-lock-storm')['ok'])
        self.assertTrue(self.wave(lock_name, 2, 4, 0, 0, 0,
                                  f'{lock_name}/c1', 'trim-lock-c1')['ok'])
        self.assertTrue(self.wave(lock_name, 3, 5, 0, 0, 0,
                                  f'{lock_name}/c2', 'trim-lock-c2')['ok'])
        self.open_order(lock_name, 6, target=2, stops=[2, 3], budget=100)
        blocked = self.move(lock_name, 7, 2, f'{lock_name}/trim-move')
        self.assertEqual(blocked['code'], 'TRIM_LOCKED', blocked)
        repaired = write(self.db, 'hydraulic repair', {
            "scene_id": lock_name, "request_id": f'{lock_name}/trim-repair',
            "expected_version": 7, "evidence_id": f'{lock_name}/trim-evidence',
            "valve": "RELIEF_STUCK", "repair_generation": 1,
            "lock_generation": 1, "bench_passed": True})
        self.assertTrue(repaired['ok'], repaired)
        self.assertTrue(self.move(lock_name, 8, 2, f'{lock_name}/trim-move-ok')['ok'])
        self.assertTrue(audit(self.db)['ok'])

    # -- handover, fresh calm/resume and the shared comparison beat --------

    def complete_book(self, name, route, min_margin=0):
        """Create the exact device, storm+calm prelude, order, moves, close."""
        self.create_book(name)
        self.storm_and_two_calms(name)
        self.open_order(name, 4, min_margin=min_margin)
        version = 5
        for index, target_height in enumerate(route, start=1):
            result = self.move(name, version, target_height, f'{name}/move-{index}')
            self.assertTrue(result['ok'], result)
            version += 1
        handed = self.close(name, version)
        self.assertTrue(handed['ok'], handed)
        return version + 1  # next expected_version after close

    def recalm_and_resume(self, name, version):
        """Two fresh calm beats at ticks 3,4 then resume (generation 1)."""
        calm3 = self.wave(name, 3, version, 0, 0, 0, f'{name}/fresh-c1', f'{name}/fc1')
        self.assertTrue(calm3['ok'], calm3)
        self.assertEqual(calm3['entries']['heave']['after']['calm'], 1)
        version += 1
        calm4 = self.wave(name, 4, version, 0, 0, 0, f'{name}/fresh-c2', f'{name}/fc2')
        self.assertTrue(calm4['ok'], calm4)
        self.assertEqual(calm4['entries']['heave']['after']['calm'], 2)
        version += 1
        resumed = write(self.db, 'float resume', {
            "scene_id": name, "request_id": f'{name}/resume',
            "expected_version": version, "generation": 1})
        self.assertTrue(resumed['ok'], resumed)
        self.assertEqual(resumed['after']['mode'], 'RUN')
        return version + 1

    def test_two_books_same_wave_settle_different_pumping(self):
        direct_name = 'trim/direct-book'
        detour_name = 'trim/detour-book'
        direct_version = self.complete_book(direct_name, [1], min_margin=0)
        detour_version = self.complete_book(detour_name, [2, 1], min_margin=0)

        direct_version = self.recalm_and_resume(direct_name, direct_version)
        detour_version = self.recalm_and_resume(detour_name, detour_version)

        common = dict(tick=5, h=2, force=6000, g=0)
        direct = self.wave(direct_name, version=direct_version,
                           request=f'{direct_name}/compare', sample='trim-compare-direct',
                           **common)
        detour = self.wave(detour_name, version=detour_version,
                           request=f'{detour_name}/compare', sample='trim-compare-detour',
                           **common)
        self.assertTrue(direct['ok'], direct)
        self.assertTrue(detour['ok'], detour)

        for label, result in (('direct', direct), ('detour', detour)):
            heave = result['entries']['heave']
            # Post-handover cable state is the actual U at z=1 (zero): the
            # handed-over elastic energy is not re-settled as old stock.
            self.energies(heave['cable_before'], U=0)
            self.energies(heave['cable_after'], U=1, tension=2000)
            self.energies(heave, W=6, A=5)
            self.assertEqual(heave['d'], 1)

        dp = direct['entries']['pump']
        self.assertEqual((dp['q'], dp['n'], dp['a']), (0, 0, 0))
        self.assertEqual(dp['after']['x'], 1)
        self.assertEqual(dp['tank_pumped']['v'], 1)
        self.energies(dp, B=0, mechanical=5)
        self.assertEqual(Scene(self.db, direct_name).state('accumulators')['v'], 1)

        tp = detour['entries']['pump']
        self.assertEqual((tp['q'], tp['n'], tp['a']), (1, 1, 1))
        self.assertEqual(tp['after']['x'], 1)
        self.assertEqual(tp['tank_pumped']['v'], 2)
        self.energies(tp['tank_pumped'], E=8)
        self.energies(tp, B=5, mechanical=0)
        self.assertEqual(Scene(self.db, detour_name).state('accumulators')['v'], 2)

        self.assertTrue(audit(self.db)['ok'])

    # -- pure planner stability -------------------------------------------

    def test_planner_ranking_is_deterministic_and_budget_aware(self):
        cf = dict(TRIM_FLOAT)
        ch = dict(TRIM_HYD)
        cylinder = dict(valve='HEALTHY', locked=False, lock_generation=0)
        routes = trim.enumerate_routes(cf, ch, (0, 0, 0), [1, 2], 1, 0, 2, 4, cylinder)
        self.assertEqual([tuple(r['sequence']) for r in routes][:3],
                         [(1,), (1, 1), (2, 1)])
        self.assertEqual(trim.recommend(routes)['sequence'], [1])
        # Tight budget removes the 4 J detour but keeps the 3 J direct.
        tight = trim.enumerate_routes(cf, ch, (0, 0, 0), [1, 2], 1, 0, 2, 3, cylinder)
        self.assertEqual([r['sequence'] for r in tight], [[1], [1, 1]])
        # Required margin 1 excludes every route ending with x=1.
        margined = trim.enumerate_routes(cf, ch, (0, 0, 0), [1, 2], 1, 1, 2, 4, cylinder)
        self.assertEqual([r['sequence'] for r in margined], [[2, 1]])
        # Faulty valve makes every step inadmissible.
        faulty = dict(cylinder, valve='INLET_STUCK')
        self.assertEqual(trim.enumerate_routes(cf, ch, (0, 0, 0), [1, 2], 1, 0, 2, 4, faulty), [])

    # -- CLI + original audit entry replay ---------------------------------

    def test_cli_trim_flow_query_and_audit_replay(self):
        indir = Path(self.path).parent / 'trim-inputs'
        indir.mkdir(exist_ok=True)

        def input_file(label, payload):
            path = indir / f'{label}.json'
            path.write_text(json.dumps(payload), encoding='utf-8')
            return path

        def cli(*args, code=0):
            result = subprocess.run(
                [sys.executable or str(Path(sysconfig.get_config_var('BINDIR')) / 'python3'),
                 '-B', '-m', 'wave_energy', '--db', str(self.path), *args],
                cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(result.returncode, code, result.stderr or result.stdout)
            return json.loads(result.stdout)

        name = 'trim/cli-flow'
        create_path = input_file('create', {
            "scene_id": name, "request_id": "cli-create", "expected_version": 0,
            "config": joint_config()})
        self.assertTrue(cli('joint', 'create', '--input', str(create_path))['ok'])
        for tick, (h, ver, rid, sid) in enumerate(
                ((4, 1, 'cli-storm', 'cli-s0'), (0, 2, 'cli-c1', 'cli-s1'),
                 (0, 3, 'cli-c2', 'cli-s2'))):
            path = input_file(f'wave-{tick}', {
                "scene_id": name, "request_id": rid, "expected_version": ver,
                "tick": tick, "sample_id": sid, "h": h, "F": 0, "g": 0})
            self.assertTrue(cli('joint', 'step', '--input', str(path))['ok'])

        open_path = input_file('open', order_data(name, 'cli-open', 4))
        opened = cli('joint', 'trim-open', '--input', str(open_path))
        self.assertTrue(opened['ok'], opened)
        self.assertEqual(opened['plan']['recommendation']['sequence'], [1])

        query_path = input_file('query', {"scene_id": name})
        queried = cli('joint', 'trim-query', '--input', str(query_path))
        self.assertTrue(queried['ok'], queried)
        self.assertEqual(queried['plan']['recommendation']['sequence'], [1])
        queried_alt = cli('trim', 'query', '--input', str(query_path))
        self.assertTrue(queried_alt['ok'], queried_alt)
        shown = cli('trim', 'show', name)
        self.assertEqual(shown['trim']['order_id'], 'trim-1')

        move2 = input_file('move-2', {
            "scene_id": name, "request_id": "cli-move-2", "expected_version": 5, "to": 2})
        moved = cli('joint', 'trim-move', '--input', str(move2))
        self.assertTrue(moved['ok'], moved)
        self.assertEqual(moved['move']['work'], ['4', '1'])
        queried = cli('joint', 'trim-query', '--input', str(query_path))
        self.assertEqual(queried['usage']['work'], ['4', '1'])

        move1 = input_file('move-1', {
            "scene_id": name, "request_id": "cli-move-1", "expected_version": 6, "to": 1})
        self.assertTrue(cli('joint', 'trim-move', '--input', str(move1))['ok'])
        close_path = input_file('close', {
            "scene_id": name, "request_id": "cli-close", "expected_version": 7})
        closed = cli('joint', 'trim-close', '--input', str(close_path))
        self.assertTrue(closed['ok'], closed)
        self.assertEqual(closed['handover']['margin'], 1)

        report = cli('audit', name)
        self.assertTrue(report['ok'], report)
        self.assertIn(name, report['scenes'])
        self.assertGreaterEqual(report['committed_facts'], 7)


if __name__ == '__main__':
    import unittest

    unittest.main()
