"""Regression tests for the shift supply guarantee sheet (班次保供单).

The acceptance cases are the two worked examples from the task brief:

* a 3-beat sheet with two unresolved ``g`` sequences and one per-beat ticket,
  where a single causal policy can guarantee exactly one ticket even though
  each sequence alone could finish two if the future were known;
* a 2-beat, 6 J bus case exercising the stable early-completion preference,
  plus a second book with only the last-beat ticket that is driven through a
  rejected mis-report, a database reopen and completion without rearm.
"""
import json
import subprocess
import sys
from pathlib import Path

from wave_energy import shift_supply
from wave_energy.audit import audit
from wave_energy.service import show, write
from wave_energy.store import Scene
from wave_energy.values import exact

from tests.support import CASES, DatabaseCase

ROOT = Path(__file__).resolve().parents[1]

ZERO_FLOAT = {"Z": 100, "s": 0, "K": 1, "H": 100, "C": 0, "z": 0}
TANK_3L = {"L": 2, "M": 3, "V0": 10, "Pa": 100, "P0": 1, "k": 2,
           "x": 0, "v": 3, "V": 10, "Imax": 1, "eta": 1}


def joint_config(bus):
    return {"float": dict(ZERO_FLOAT), "hydraulic": dict(TANK_3L), "bus": dict(bus)}


BUS_2J = {"Smax": 2, "S": 2, "critical": 2, "ordinary": 2}
BUS_6J = {"Smax": 6, "S": 6, "critical": 2, "ordinary": 2}


def seq(sid, gs):
    return {"sequence_id": sid,
            "samples": [{"h": 0, "F": 0, "g": g} for g in gs]}


def ticket(tid, beat):
    return {"ticket_id": tid, "first_tick": beat, "last_tick": beat}


def sheet_payload(name, request, sequences, tickets, *, horizon=None,
                  expected_version=1, preference=None):
    data = {"scene_id": name, "request_id": request,
            "expected_version": expected_version, "sheet_id": f"{name}-sheet",
            "sequences": sequences, "tickets": tickets}
    if horizon is not None:
        data["horizon"] = horizon
    if preference is not None:
        data["preference"] = preference
    return data


class ShiftAcceptanceTests(DatabaseCase):
    def create_joint(self, name, bus=BUS_2J, request=None):
        result = write(self.db, 'joint create', {
            "scene_id": name, "request_id": request or f"{name}/create",
            "expected_version": 0, "config": joint_config(bus)})
        self.assertTrue(result["ok"], result)

    def step(self, name, tick, version, g, request, sample, h=0, F=0):
        return write(self.db, 'joint step', {
            "scene_id": name, "request_id": request, "expected_version": version,
            "tick": tick, "sample_id": sample, "h": h, "F": F, "g": g})

    def policy_map(self, signed):
        return {tuple((p["h"], p["F"], p["g"]) for p in node["prefix"]): node["action"]
                for node in signed["policy"]}

    def test_first_example_single_causal_sheet_guarantees_one(self):
        sequences = [seq("A", (1, 0, 1)), seq("B", (0, 1, 1))]
        tickets = [ticket("t0", 0), ticket("t1", 1), ticket("t2", 2)]

        # The same signed sheet definition is exercised against both possible
        # realisations in two separate books.
        for name, gs, expected_g in (("shift/example-a", (1, 0, 1), (6, 0, 4)),
                                     ("shift/example-b", (0, 1, 1), (0, 6, 4))):
            self.create_joint(name)
            signed = write(self.db, 'shift sign',
                           sheet_payload(name, f"{name}/sign", sequences, tickets))
            self.assertTrue(signed["ok"], signed)
            self.assertEqual(signed["guaranteed"], 1)
            self.assertEqual(signed["preference"], "EARLY")
            self.assertEqual(signed["next_decision"]["tick"], 0)
            self.assertEqual(signed["next_decision"]["prefix"], [])
            self.assertEqual(signed["next_decision"]["based_on_prefix"], [])
            self.assertEqual(signed["next_decision"]["action"], {"kind": "IDLE"})
            # Signing neither advances the beat nor touches the inventory.
            scene = Scene(self.db, name)
            self.assertEqual((scene.row["version"], scene.row["tick"]), (2, 0))
            self.assertEqual(scene.state("accumulators")["v"], 3)
            self.energies(scene.state("buses"), S=2)

            policy = self.policy_map(signed)
            # Before any report is admitted the query already shows the
            # certified count and the root decision with its empty prefix.
            pre_view = show(self.db, "joint", name)["shift"]
            self.assertEqual(pre_view["guaranteed"], 1)
            self.assertEqual(pre_view["next_decision"]["tick"], 0)
            self.assertEqual(pre_view["next_decision"]["based_on_prefix"], [])
            self.assertEqual(pre_view["next_decision"]["action"], {"kind": "IDLE"})
            # One coherent policy tree: the root decision is shared by both
            # sequences and is IDLE; later decisions split only after the
            # admitted prefix distinguishes the sequences.
            self.assertEqual(policy[()], {"kind": "IDLE"})
            self.assertEqual(policy[((0, 0, 1),)], {"kind": "IDLE"})
            self.assertEqual(policy[((0, 0, 0),)], {"kind": "TICKET", "ticket_id": "t1"})
            self.assertEqual(policy[((0, 0, 1), (0, 0, 0))],
                             {"kind": "TICKET", "ticket_id": "t2"})
            self.assertEqual(policy[((0, 0, 0), (0, 0, 1))],
                             {"kind": "TICKET", "ticket_id": "t2"})

            for tick, g in enumerate(gs):
                result = self.step(name, tick, 2 + tick, g,
                                   f"{name}/w{tick}", f"{name}/s{tick}")
                self.assertTrue(result["ok"], result)
                self.energies(result["entries"]["generation"], G=expected_g[tick])
                self.assertEqual(result["shift"]["sheet_id"], f"{name}-sheet")
                if name.endswith("a"):
                    self._assert_path_a_tick(tick, result)
                else:
                    self._assert_path_b_tick(tick, result)

            view = show(self.db, "joint", name)["shift"]
            self.assertEqual(view["guaranteed"], 1)
            self.assertEqual(view["status"], "CLOSED")
            self.assertIsNone(view["next_decision"])
            by_ticket = {t["ticket_id"]: t for t in view["tickets"]}
            if name.endswith("a"):
                self.assertEqual(view["completed_tickets"], ["t2"])
                self.assertEqual(by_ticket["t2"]["status"], "COMPLETED")
                self.assertEqual(by_ticket["t0"]["status"], "EXPIRED")
                self.assertEqual(by_ticket["t1"]["status"], "EXPIRED")
            else:
                self.assertEqual(view["completed_tickets"], ["t1", "t2"])
                self.assertEqual(by_ticket["t1"]["status"], "COMPLETED")
                self.assertEqual(by_ticket["t2"]["status"], "COMPLETED")
                self.assertEqual(by_ticket["t0"]["status"], "EXPIRED")
            # The dedicated shift query agrees with the joint projection.
            shifted = show(self.db, "shift", name)
            self.assertTrue(shifted["ok"], shifted)
            self.assertEqual(shifted["shift"]["completed_count"], len(view["completed_tickets"]))
            # Every completed ticket is backed by a full ordinary beat supply.
            for outcome in view["outcomes"]:
                if outcome["completed_ticket"]:
                    self.assertEqual(exact(outcome["ordinary_served"]), BUS_2J["ordinary"])
                    self.assertEqual(outcome["ordinary_reason"], "SUPPLIED")

        report = audit(self.db)
        self.assertTrue(report["ok"], report)

    def test_root_ticket_trap_is_settled_by_the_real_modules(self):
        # The reason the signed sheet cannot promise two tickets: sharing the
        # root decision "do t0" fails the ordinary group on sequence B's first
        # report, exactly as hydraulics + electrical settle it.
        name = "shift/root-trap"
        self.create_joint(name, BUS_2J)
        scene = Scene(self.db, name)
        config = joint_config(BUS_2J)
        action = {"kind": "TICKET", "ticket_id": "t0"}

        state_a = shift_supply.initial_state(scene)
        next_a, outcome_a = shift_supply.simulate_tick(config, state_a, (0, 0, 1), action)
        self.assertTrue(outcome_a["critical_ok"])
        self.assertTrue(outcome_a["ordinary_full"])
        self.assertEqual(outcome_a["ordinary_reason"], "SUPPLIED")
        self.assertEqual(next_a["ordinary"]["mode"], "ON")
        self.assertEqual(exact(next_a["bus"]["S"]), 2)
        self.assertEqual(exact(outcome_a["generation"]["G"]), 6)

        state_b = shift_supply.initial_state(scene)
        next_b, outcome_b = shift_supply.simulate_tick(config, state_b, (0, 0, 0), action)
        self.assertTrue(outcome_b["critical_ok"])  # critical still held
        self.assertFalse(outcome_b["ordinary_full"])  # ordinary gets no full beat
        self.assertEqual(outcome_b["ordinary_reason"], "INSUFFICIENT_ENERGY")
        self.assertEqual(next_b["ordinary"]["mode"], "CUT")
        self.assertEqual(exact(next_b["bus"]["S"]), 0)
        self.assertEqual(exact(outcome_b["generation"]["G"]), 0)

        # The root IDLE decision keeps the ordinary group connected on B;
        # with the 2 J bus and zero generation the critical load exhausts it.
        state_idle = shift_supply.initial_state(scene)
        next_idle, outcome_idle = shift_supply.simulate_tick(
            config, state_idle, (0, 0, 0), {"kind": "IDLE"})
        self.assertTrue(outcome_idle["critical_ok"])
        self.assertEqual(outcome_idle["ordinary_reason"], "SHIFT_IDLE")
        self.assertEqual(next_idle["ordinary"]["mode"], "ON")
        self.assertEqual(exact(next_idle["bus"]["S"]), 0)

    def _assert_path_a_tick(self, tick, result):
        ordinary = result["entries"]["supply"]["ordinary"]
        bus_after = result["entries"]["bus"]["after"]
        critical = result["entries"]["supply"]["critical"]
        shift = result["shift"]
        if tick == 0:
            self.assertEqual(shift["action"], {"kind": "IDLE"})
            self.assertIsNone(shift["completed_ticket"])
            self.assertEqual(ordinary["reason"], "SHIFT_IDLE")
            self.assertEqual(ordinary["after"], "ON")
            self.energies(ordinary, served=0, unmet=2)
            self.energies(critical, served=2)
            self.energies(bus_after, S=2)
        elif tick == 1:
            self.assertEqual(shift["action"], {"kind": "IDLE"})
            self.assertIsNone(shift["completed_ticket"])
            self.assertEqual(ordinary["reason"], "SHIFT_IDLE")
            self.assertEqual(ordinary["after"], "ON")
            self.energies(ordinary, served=0)
            self.energies(critical, served=2)
            self.assertEqual(critical["reason"], "SUPPLIED")
            self.energies(bus_after, S=0)
        else:
            self.assertEqual(shift["action"], {"kind": "TICKET", "ticket_id": "t2"})
            self.assertEqual(shift["completed_ticket"], "t2")
            self.assertEqual(ordinary["reason"], "SUPPLIED")
            self.energies(ordinary, served=2)
            self.energies(bus_after, S=0)

    def _assert_path_b_tick(self, tick, result):
        ordinary = result["entries"]["supply"]["ordinary"]
        bus_after = result["entries"]["bus"]["after"]
        if tick == 0:
            self.assertEqual(result["shift"]["action"], {"kind": "IDLE"})
            self.assertIsNone(result["shift"]["completed_ticket"])
            self.assertEqual(ordinary["reason"], "SHIFT_IDLE")
            self.assertEqual(ordinary["after"], "ON")
            self.energies(ordinary, served=0)
            self.energies(result["entries"]["bus"]["after"], S=0)
        elif tick == 1:
            self.assertEqual(result["shift"]["action"], {"kind": "TICKET", "ticket_id": "t1"})
            self.assertEqual(result["shift"]["completed_ticket"], "t1")
            self.assertEqual(ordinary["reason"], "SUPPLIED")
            self.energies(ordinary, served=2)
            self.energies(bus_after, S=2)
        else:
            self.assertEqual(result["shift"]["action"], {"kind": "TICKET", "ticket_id": "t2"})
            self.assertEqual(result["shift"]["completed_ticket"], "t2")
            self.energies(ordinary, served=2)
            self.energies(bus_after, S=2)

    def test_second_example_stable_early_preference_names_completed_ticket(self):
        name = "shift/early-preference"
        self.create_joint(name, BUS_6J)
        sequences = [seq("S1", (0, 0))]
        tickets = [ticket("t0", 0), ticket("t1", 1)]
        signed = write(self.db, "shift sign",
                       sheet_payload(name, f"{name}/sign", sequences, tickets))
        self.assertTrue(signed["ok"], signed)
        self.assertEqual(signed["guaranteed"], 1)
        # Both arrangements guarantee one; the stable preference takes the
        # early ticket and finishes it on the first beat.
        self.assertEqual(signed["next_decision"]["action"],
                         {"kind": "TICKET", "ticket_id": "t0"})

        first = self.step(name, 0, 2, 0, f"{name}/w0", f"{name}/s0")
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["shift"]["completed_ticket"], "t0")
        self.assertEqual(first["shift"]["action"], {"kind": "TICKET", "ticket_id": "t0"})
        self.energies(first["entries"]["supply"]["ordinary"], served=2)
        self.assertEqual(first["entries"]["supply"]["ordinary"]["reason"], "SUPPLIED")
        self.energies(first["entries"]["bus"]["after"], S=2)

        view = show(self.db, "joint", name)["shift"]
        self.assertEqual(view["next_decision"]["action"], {"kind": "IDLE"})
        self.assertEqual(view["next_decision"]["based_on_prefix"],
                         [{"h": 0, "F": 0, "g": 0}])

        second = self.step(name, 1, 3, 0, f"{name}/w1", f"{name}/s1")
        self.assertTrue(second["ok"], second)
        # The last-beat ticket is deliberately not assigned (its attempt could
        # not be fully powered after the early completion); it expires.
        self.assertEqual(second["shift"]["action"], {"kind": "IDLE"})
        self.assertIsNone(second["shift"]["completed_ticket"])
        self.assertEqual(second["entries"]["supply"]["ordinary"]["reason"], "SHIFT_IDLE")
        self.assertEqual(second["entries"]["supply"]["ordinary"]["after"], "ON")

        view = show(self.db, "joint", name)["shift"]
        self.assertEqual(view["completed_tickets"], ["t0"])
        statuses = {t["ticket_id"]: t["status"] for t in view["tickets"]}
        self.assertEqual(statuses, {"t0": "COMPLETED", "t1": "EXPIRED"})
        # The receipt of the completing beat names the actual ticket.
        receipt = show(self.db, "joint", name, request=f"{name}/w0")["receipt"]
        self.assertEqual(receipt["shift"]["completed_ticket"], "t0")
        # No group was ever cut, so no rearm maintenance exists.
        self.assertEqual(Scene(self.db, name).records("maintenance"), [])
        self.assertEqual(Scene(self.db, name).state("ordinary_loads")["mode"], "ON")
        self.assertTrue(audit(self.db)["ok"])

    def test_rejected_misreport_reopen_and_completion_without_rearm(self):
        name = "shift/reopen-only-last"
        self.create_joint(name, BUS_6J)
        sequences = [seq("S1", (0, 0))]
        tickets = [ticket("t1", 1)]  # only the last-beat ticket
        signed = write(self.db, "shift sign",
                       sheet_payload(name, f"{name}/sign", sequences, tickets))
        self.assertTrue(signed["ok"], signed)
        self.assertEqual(signed["guaranteed"], 1)
        self.assertEqual(signed["next_decision"]["action"], {"kind": "IDLE"})

        first = self.step(name, 0, 2, 0, f"{name}/w0", f"{name}/s0")
        self.assertTrue(first["ok"], first)
        self.assertIsNone(first["shift"]["completed_ticket"])
        ordinary = first["entries"]["supply"]["ordinary"]
        self.energies(ordinary, served=0)
        self.assertEqual(ordinary["after"], "ON")
        self.assertEqual(ordinary["reason"], "SHIFT_IDLE")
        self.energies(first["entries"]["bus"]["after"], S=4)

        view = show(self.db, "joint", name)["shift"]
        self.assertEqual(view["prefix"], [{"h": 0, "F": 0, "g": 0}])
        self.assertEqual(view["next_decision"], {
            "tick": 1,
            "based_on_prefix": [{"h": 0, "F": 0, "g": 0}],
            "action": {"kind": "TICKET", "ticket_id": "t1"}})

        # Close the library and reopen, as in the handover recovery tests.
        self.db.close()
        self.db = self.open()
        self.addCleanup(self.db.close)

        # Mis-report the last beat as 1 L of relief: no still-possible
        # sequence carries g=1 at tick 1, so the submission is rejected.
        bad = write(self.db, 'joint step', {
            "scene_id": name, "request_id": f"{name}/w1-bad",
            "expected_version": 3, "tick": 1, "sample_id": f"{name}/s1-bad",
            "h": 0, "F": 0, "g": 1})
        self.assertFalse(bad["ok"], bad)
        self.assertEqual(bad["code"], "SHIFT_SEQUENCE_MISMATCH")
        self.assertEqual(bad["possible_sequences"], ["S1"])

        # The rejection leaves the first beat's facts, the oil and the pending
        # ticket untouched.
        scene = Scene(self.db, name)
        self.assertEqual((scene.row["tick"], scene.row["version"]), (1, 3))
        self.assertEqual(scene.state("accumulators")["v"], 3)
        self.energies(scene.state("accumulators"), E=12)
        self.energies(scene.state("buses"), S=4)
        samples = scene.records("samples")
        self.assertEqual([(s["tick"], s["payload"]["g"]) for s in samples], [(0, 0)])
        self.assertEqual(len(scene.records("shift_outcomes")), 1)
        view = show(self.db, "joint", name)["shift"]
        self.assertEqual({t["ticket_id"]: t["status"] for t in view["tickets"]},
                         {"t1": "PENDING"})
        self.assertEqual(scene.state("ordinary_loads")["mode"], "ON")
        rejected_receipt = show(self.db, "joint", name,
                                request=f"{name}/w1-bad")["receipt"]
        self.assertFalse(rejected_receipt["ok"])
        self.assertEqual(rejected_receipt["code"], "SHIFT_SEQUENCE_MISMATCH")

        # New request identity, the originally scheduled zero-relief report.
        good_payload = {
            "scene_id": name, "request_id": f"{name}/w1-ok",
            "expected_version": 3, "tick": 1, "sample_id": f"{name}/s1",
            "h": 0, "F": 0, "g": 0}
        done = write(self.db, 'joint step', good_payload)
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["shift"]["action"], {"kind": "TICKET", "ticket_id": "t1"})
        self.assertEqual(done["shift"]["completed_ticket"], "t1")
        self.energies(done["entries"]["supply"]["ordinary"], served=2)
        self.assertEqual(done["entries"]["supply"]["ordinary"]["reason"], "SUPPLIED")
        # The ordinary group stayed connected through the idle first beat, so
        # the ticket completes with no rearm operation.
        self.assertEqual(Scene(self.db, name).records("maintenance"), [])
        self.assertEqual(Scene(self.db, name).state("ordinary_loads")["mode"], "ON")
        self.energies(Scene(self.db, name).state("buses"), S=0)

        # Re-sending the accepted sample with the same request id replays the
        # original receipt instead of booking a second completion.
        again = write(self.db, 'joint step', dict(good_payload))
        self.assertEqual(again, done)
        view = show(self.db, "joint", name)["shift"]
        self.assertEqual(view["completed_tickets"], ["t1"])
        self.assertEqual(view["completed_count"], 1)
        self.assertEqual(len(Scene(self.db, name).records("shift_outcomes")), 2)
        self.assertTrue(audit(self.db)["ok"])


class ShiftValidationTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.name = "shift/validation"
        write(self.db, 'joint create', {
            "scene_id": self.name, "request_id": "v-create", "expected_version": 0,
            "config": joint_config(BUS_2J)})
        self.sequences = [seq("S1", (0, 0))]
        self.tickets = [ticket("t1", 1)]

    def sign(self, request="v-sign", **overrides):
        data = sheet_payload(self.name, request, self.sequences, self.tickets)
        data.update(overrides)
        return write(self.db, 'shift sign', data)

    def test_payload_bounds_and_strict_fields(self):
        bad_cases = [
            ({"sequences": [seq(f"S{i}", (0, 0)) for i in range(5)]}, "OUT_OF_RANGE"),
            ({"tickets": [ticket(f"t{i}", 0) for i in range(7)]}, "OUT_OF_RANGE"),
            ({"horizon": 0}, "INVALID_INTEGER"),
            ({"horizon": 7}, "INVALID_INTEGER"),
            ({"horizon": 2, "sequences": [seq("S1", (0,))]}, "OUT_OF_RANGE"),
            ({"tickets": [{"ticket_id": "x", "first_tick": 0, "last_tick": 2}]}, "OUT_OF_RANGE"),
            ({"tickets": [{"ticket_id": "x", "first_tick": 2, "last_tick": 1}]}, "INVALID_FIELDS"),
            ({"preference": "RANDOM"}, "INVALID_FIELDS"),
            ({"bogus": 1}, "INVALID_FIELDS"),
            ({"sequences": [seq("S1", (0, 9999))]}, "INVALID_INTEGER"),
            ({"sequences": [{"sequence_id": "S1",
                              "samples": [{"h": 0, "F": 0, "g": 0}, {"h": 0, "F": 0, "g": 0}],
                              "extra": 1}]}, "INVALID_FIELDS"),
        ]
        for index, (overrides, code) in enumerate(bad_cases):
            with self.subTest(code=code, index=index):
                result = self.sign(f"v-bad-{index}", **overrides)
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["code"], code, result)
        # No sheet was created by the rejected attempts.
        missing = show(self.db, "shift", self.name)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "SHIFT_SHEET_NOT_FOUND")

    def test_both_loads_must_be_connected_at_signing(self):
        name = "shift/disabled-ordinary"
        config = joint_config({"Smax": 2, "S": 2, "critical": 2, "ordinary": 0})
        created = write(self.db, 'joint create',
                        {"scene_id": name, "request_id": "d-create", "expected_version": 0,
                         "config": config})
        self.assertTrue(created["ok"], created)
        result = write(self.db, 'shift sign',
                       sheet_payload(name, "d-sign", [seq("S1", (0,))], [ticket("t0", 0)]))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "SHIFT_LOADS_NOT_ON", result)

    def test_sheet_is_unique_and_signing_is_idempotent(self):
        # A one-beat zero-relief book on the 2 J bus is feasible for the
        # critical load even though the ticket cannot be powered; the sheet
        # is still signable with guaranteed count 0.
        payload = sheet_payload(self.name, "v-sign-once",
                                [seq("S1", (0,))], [ticket("t0", 0)])
        first = write(self.db, 'shift sign', payload)
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["guaranteed"], 0)
        # A new request cannot sign a second sheet for the same scene.
        second = write(self.db, 'shift sign',
                       sheet_payload(self.name, "v-sign-again",
                                     [seq("S1", (0,))], [ticket("t0", 0)],
                                     expected_version=2))
        self.assertFalse(second["ok"])
        self.assertEqual(second["code"], "SHIFT_SHEET_EXISTS")
        # The identical signed request replays the original receipt.
        repeat = write(self.db, 'shift sign', dict(payload))
        self.assertEqual(repeat, first)
        self.assertEqual(len(Scene(self.db, self.name).records("shift_sheets")), 1)
        self.assertTrue(audit(self.db)["ok"])

    def test_shift_command_requires_joint_scene(self):
        float_name = "shift/float-only"
        created = write(self.db, 'float create', {
            "scene_id": float_name, "request_id": "f-create", "expected_version": 0,
            "config": {"float": dict(ZERO_FLOAT)}})
        self.assertTrue(created["ok"], created)
        result = write(self.db, 'shift sign',
                       sheet_payload(float_name, "f-sign", [seq("S1", (0,))], []))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "WRONG_STEP_OWNER", result)

    def test_unsigned_joint_drill_still_supplies_the_original_way(self):
        fixtures = CASES["inlet-normal"]
        name = fixtures[0]["input"]["scene_id"]
        results = self.run_fixtures(fixtures)
        step = results[1]
        self.assertTrue(step["ok"], step)
        self.assertNotIn("shift", step)
        projection = show(self.db, "joint", name)
        self.assertIsNone(projection["shift"])
        self.energies(step["entries"]["supply"]["ordinary"], served=3)
        self.assertTrue(audit(self.db)["ok"])


class ShiftCliTests(DatabaseCase):
    def test_cli_sign_show_and_joint_alias(self):
        db_path = self.path
        work = db_path.parent
        create_path = work / "shift-create.json"
        sign_path = work / "shift-sign.json"
        create_path.write_text(json.dumps({
            "scene_id": "cli/shift", "request_id": "cli-c", "expected_version": 0,
            "config": joint_config(BUS_2J)}), encoding="utf-8")
        sign_path.write_text(json.dumps(sheet_payload(
            "cli/shift", "cli-s",
            [seq("A", (1, 0, 1)), seq("B", (0, 1, 1))],
            [ticket("t0", 0), ticket("t1", 1), ticket("t2", 2)])), encoding="utf-8")

        def cli(*args):
            result = subprocess.run(
                [sys.executable or "python3", "-B", "-m", "wave_energy",
                 "--db", str(db_path), *args],
                cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            return json.loads(result.stdout)

        created = cli("joint", "create", "--input", str(create_path))
        self.assertTrue(created["ok"], created)
        signed = cli("shift", "sign", "--input", str(sign_path))
        self.assertTrue(signed["ok"], signed)
        self.assertEqual(signed["guaranteed"], 1)
        shown = cli("shift", "show", "cli/shift")
        self.assertTrue(shown["ok"], shown)
        self.assertEqual(shown["shift"]["guaranteed"], 1)
        joint_shown = cli("joint", "show", "cli/shift")
        self.assertIsNotNone(joint_shown["shift"])

        # The joint-namespace alias reaches the same handler on a fresh book.
        create2 = work / "shift-create-2.json"
        sign2 = work / "shift-sign-2.json"
        create2.write_text(create_path.read_text(encoding="utf-8").replace("cli/shift", "cli/alias")
                            .replace("cli-c", "cli-c2"), encoding="utf-8")
        sign2.write_text(sign_path.read_text(encoding="utf-8").replace("cli/shift", "cli/alias")
                         .replace("cli-s", "cli-s2"), encoding="utf-8")
        self.assertTrue(cli("joint", "create", "--input", str(create2))["ok"])
        aliased = cli("joint", "shift-sign", "--input", str(sign2))
        self.assertTrue(aliased["ok"], aliased)
        self.assertEqual(aliased["guaranteed"], 1)
        report = cli("audit")
        self.assertTrue(report["ok"], report)
