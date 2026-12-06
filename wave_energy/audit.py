"""Rebuild accepted events in a disposable SQLite database and compare rows.

The strict replay audit remains authoritative for ledger integrity.  When the
only break is a disputed dispatch request ``g`` on a joint sample (two records
of the same scene/tick/sample identity agree on every other raw field but
disagree on the integer release request), :func:`audit` additionally performs
a read-only dispatch-evidence review.  The review replays the committed facts
under both requested quantities, keeps every concrete settlement allowed by
:mod:`wave_energy.hydraulics` and :mod:`wave_energy.electrical`, and says
whether the surviving evidence still fixes the critical load at ``ON`` or
``CUT``.  It never writes samples, receipts or asset state.
"""
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import electrical, heave, hydraulics
from .service import failure, write
from .store import ASSETS, LEDGERS, connect, initialize
from .values import Rejection, dump, exact, identity, integer


# Derived receipts are compared for the original committed identities. Rejections
# and alias receipts do not drive the physical replay.
PROJECTIONS = {
    'samples': 'tick', **dict.fromkeys(LEDGERS, 'tick'),
    'maintenance': 'version', **dict.fromkeys(ASSETS, 'scene_id'), 'scenes': 'scene_id',
}

# At most this many fully itemised concrete physical states are kept at any
# fact boundary.  Beyond it the review merges the surviving states into a
# sound conservative envelope rather than dropping a possibility and signing.
STATE_LIMIT = 16


def compare(db, replay, name):
    differences = []
    head = replay.execute('SELECT tick FROM scenes WHERE scene_id=?', (name,)).fetchone()
    for priority, (table, key) in enumerate(PROJECTIONS.items()):
        query = f'SELECT * FROM {table} WHERE scene_id=? ORDER BY {key}'
        live = {row[key]: dict(row) for row in db.execute(query, (name,))}
        rebuilt = {row[key]: dict(row) for row in replay.execute(query, (name,))}
        for identity_ in sorted(live.keys() | rebuilt.keys()):
            actual, expected = live.get(identity_), rebuilt.get(identity_)
            if actual == expected:
                continue
            row = expected or actual
            tick = row.get('tick')
            if tick is None:
                tick = head['tick'] if head else 0
            columns = [col for col in row if actual is None or expected is None
                       or actual[col] != expected[col]]
            differences.append((tick, priority, identity_,
                                dict(object=table, tick=tick, key=identity_, columns=columns,
                                     actual=actual, expected=expected)))
    return differences


def audit(db, name=None):
    db.execute('BEGIN')
    try:
        names = [row[0] for row in db.execute('SELECT scene_id FROM scenes ORDER BY scene_id')
                 if name is None or row[0] == name]
        if name is not None and not names:
            return failure('SCENE_NOT_FOUND')
        facts = db.execute('SELECT * FROM facts ORDER BY seq')
        with TemporaryDirectory(prefix='wave-audit-') as temp:
            with closing(connect(Path(temp) / 'replay.sqlite')) as replay:
                initialize(replay)
                count = 0
                discrepancies = []
                for fact in facts:
                    scene = fact['scene_id']
                    if scene not in names:
                        continue
                    try:
                        result = write(replay, fact['command'], json.loads(fact['payload']))
                    except (TypeError, ValueError, KeyError) as error:
                        result = failure('INVALID_FACT', detail=str(error))
                    if not result['ok'] or result['version'] != fact['version']:
                        return failure('AUDIT_MISMATCH', scene_id=scene, object='facts',
                                       tick=fact['tick'], result=result)
                    query = 'SELECT * FROM receipts WHERE scene_id=? AND request_id=?'
                    key = (scene, fact['request_id'])
                    if db.execute(query, key).fetchone() != replay.execute(query, key).fetchone():
                        discrepancies.append((fact['tick'], len(PROJECTIONS), scene,
                                              dict(scene_id=scene, object='receipts',
                                                   tick=fact['tick'], key=fact['request_id'])))
                    actual_fact = replay.execute('SELECT * FROM facts WHERE scene_id=? AND version=?',
                                                 (scene, fact['version'])).fetchone()
                    if any(fact[k] != actual_fact[k] for k in fact.keys() if k != 'seq'):
                        return failure('AUDIT_MISMATCH', scene_id=scene, object='facts', tick=fact['tick'])
                    count += 1
                scene_rows = {}
                for scene in names:
                    scene_rows[scene] = compare(db, replay, scene)
                    for tick, priority, _, row in scene_rows[scene]:
                        discrepancies.append((tick, priority, scene, dict(row, scene_id=scene)))
                if discrepancies:
                    chosen = min(discrepancies, key=lambda item: item[:3])
                    report = failure('AUDIT_MISMATCH', **chosen[3])
                    evidence = dispatch_evidence(db, chosen[2], scene_rows[chosen[2]])
                    if evidence is not None:
                        report['dispatch_evidence'] = evidence
                    return report
                return dict(ok=True, scenes=names, committed_facts=count)
    finally:
        db.rollback()


# ---------------------------------------------------------------------------
# Dispatch-evidence review
#
# Only the narrow "same scene, same tick, same sample identity, same raw fields
# except for a legal integer g" discrepancy is eligible.  Rejection receipts,
# alias receipts and entries projected from the disputed sample cannot testify
# for either request quantity; committed facts (including successful rearms)
# are the only evidence the review reads.
# ---------------------------------------------------------------------------

def _sample_payloads(db, scene):
    rows = db.execute('SELECT tick, source_id, payload FROM samples WHERE scene_id=?',
                      (scene,)).fetchall()
    return {(row['tick'], row['source_id']): json.loads(row['payload']) for row in rows}


def disputed_samples(db, scene, differences):
    """Return ``{tick: (fact_g, sample_g)}`` for an eligible dispute, else None."""
    if not differences or any(row['object'] != 'samples' for _, _, _, row in differences):
        return None
    head = db.execute('SELECT mode FROM scenes WHERE scene_id=?', (scene,)).fetchone()
    if head is None or head['mode'] != 'joint':
        return None
    samples = _sample_payloads(db, scene)
    facts = db.execute('SELECT tick, request_id, payload FROM facts '
                       "WHERE scene_id=? AND command='joint step' ORDER BY version",
                       (scene,)).fetchall()
    committed = {}
    for fact in facts:
        payload = json.loads(fact['payload'])
        committed[(fact['tick'], identity(payload, 'sample_id'))] = payload
    disputes = {}
    for _, _, _, row in differences:
        tick = row['tick']
        actual, expected = row['actual'], row['expected']
        live = json.loads(actual['payload']) if actual else None
        rebuilt = json.loads(expected['payload']) if expected else None
        if live is None or rebuilt is None:
            return None
        if set(live) != set(rebuilt) or any(live[key] != rebuilt[key] for key in live if key != 'g'):
            return None
        try:
            live_g, fact_g = integer(live, 'g', 0, 1000), integer(rebuilt, 'g', 0, 1000)
        except Rejection:
            return None
        if live_g == fact_g:
            return None
        key = (tick, actual['source_id'])
        fact_payload = committed.get(key)
        if fact_payload is None or fact_payload.get('g') != fact_g:
            return None
        if samples.get(key) != live:
            return None
        prior = disputes.get(tick)
        if prior is not None and prior != (fact_g, live_g):
            return None
        disputes[tick] = (fact_g, live_g)
    return disputes


class Branch:
    """One fully itemised physical state carried along a settlement branch."""

    def __init__(self, state, interpretations, trace):
        self.state = state
        self.interpretations = interpretations
        self.trace = trace

    def key(self):
        # Two branches with identical physical state but different disputed
        # request choices stay distinct: the interpretation itself is evidence.
        return dump((self.state, dict(sorted(self.interpretations.items()))))


class Envelope:
    """Conservative over-approximation of every surviving concrete state."""

    def __init__(self, config, branches):
        self.config = config
        tanks = [branch.state['accumulators']['v'] for branch in branches]
        stores = [exact(branch.state['buses']['S']) for branch in branches]
        self.v_low, self.v_high = min(tanks), max(tanks)
        self.s_low, self.s_high = min(stores), max(stores)
        self.critical_modes = {branch.state['critical_loads']['mode'] for branch in branches}
        self.ordinary_modes = {branch.state['ordinary_loads']['mode'] for branch in branches}
        self.cylinders = {dump(branch.state['cylinders'])
                          for branch in branches}
        self.floats = {dump(branch.state['floats']) for branch in branches}
        self.moorings = {dump(branch.state['moorings']) for branch in branches}
        self.interpretations = {}
        for branch in branches:
            for tick, value in branch.interpretations.items():
                self.interpretations.setdefault(tick, set()).add(value)
        self.trace = list(branches[0].trace)

    def cylinder_variants(self):
        return [json.loads(text) for text in sorted(self.cylinders)]


def dispatch_evidence(db, scene, differences):
    disputes = disputed_samples(db, scene, differences)
    if disputes is None:
        return None
    head = db.execute('SELECT * FROM scenes WHERE scene_id=?', (scene,)).fetchone()
    config = json.loads(head['config'])
    initial = json.loads(head['initial'])
    facts = [dict(row) for row in db.execute(
        'SELECT * FROM facts WHERE scene_id=? ORDER BY seq', (scene,))]

    disputed = [dict(tick=tick, ledger_value=values[0], sample_value=values[1])
                for tick, values in sorted(disputes.items())]
    review = _DispatchReview(db, scene, config, initial, facts, disputes, disputed)
    return review.run()


class _DispatchReview:
    def __init__(self, db, scene, config, initial, facts, disputes, disputed):
        self.db = db
        self.scene = scene
        self.config = config
        self.initial = initial
        self.facts = facts
        self.disputes = disputes
        self.disputed = disputed
        self.branches = [Branch(initial, {}, [])]
        self.envelope = None
        self.evidence = []
        self.dead = []

    def run(self):
        for fact in self.facts:
            payload = json.loads(fact['payload'])
            if fact['command'] == 'joint create':
                continue
            if fact['command'] == 'joint step':
                self.joint_fact(fact, payload)
            else:
                self.change_fact(fact, payload)
        if self.envelope is not None:
            return self.envelope_result()
        if not self.branches:
            return self.incompatible_result()
        modes = {branch.state['critical_loads']['mode'] for branch in self.branches}
        if len(modes) == 1:
            mode = next(iter(modes))
            basis = (f"全部 {len(self.branches)} 条相容解释在末拍 {self.facts[-1]['tick']} "
                     f"均保持关键组 {mode}；每条解释按争议拍的两种请求量分别结算，"
                     f"且与全部已提交事实相容。")
            return self.result(mode, 'concrete', basis)
        basis = ("现有事实无法在争议请求量之间作出区分：相容解释同时允许关键组 "
                 + '、'.join(sorted(modes))
                 + "。需要新的已受理操作（例如成功重接）或独立现场确认才能定论。")
        return self.result('UNVERIFIED', 'concrete', basis)

    # -- joint steps -------------------------------------------------------

    def joint_fact(self, fact, payload):
        tick = fact['tick']
        if tick in self.disputes:
            values = sorted(set(self.disputes[tick]))
        else:
            values = [integer(payload, 'g', 0, 1000)]
        if self.envelope is not None:
            self.envelope_step(tick, payload, values)
            return
        survivors = {}
        for branch in self.branches:
            for g in values:
                state, detail = self.simulate_step(branch.state, payload, g)
                interpretations = dict(branch.interpretations)
                if tick in self.disputes:
                    interpretations[tick] = g
                trace = branch.trace + [dict(tick=tick, g=g, detail=detail)]
                if state is None:
                    self.dead.append(dict(tick=tick, g=g, reason=detail))
                    continue
                candidate = Branch(state, interpretations, trace)
                survivors.setdefault(candidate.key(), candidate)
        self.branches = list(survivors.values())
        if len(self.branches) > STATE_LIMIT:
            self.envelope = Envelope(self.config, self.branches)
            self.envelope.trace.append(dict(
                tick=tick,
                detail=f"具体物理状态在事实边界达到 {len(self.branches)} 种，超过 "
                       f"{STATE_LIMIT} 份逐条推演上限；归并为油量、母线电量与负载"
                       "状态的保守包络，未丢弃任何可能性。"))

    def simulate_step(self, state, payload, g):
        # Each branch needs an independent state: nested asset payloads are
        # replaced below, so start from a deep copy of the committed state.
        state = json.loads(dump(state))
        data = dict(payload, g=g)
        try:
            body, cable, frame = heave.step(
                self.config['float'], state['floats'], state['moorings'], data, False)
            cylinder, tank, pump, gen = hydraulics.step(
                self.config['hydraulic'], state['cylinders'], state['accumulators'],
                frame['d'], frame['A'], data, body['mode'] == 'PARKED')
            bus, loads, delivery = electrical.step(
                self.config['bus'], state['buses'], state['critical_loads'],
                state['ordinary_loads'], gen['G'])
            # A cut load stays cut until an accepted bus rearm fact reconnects
            # it; recovered generation alone never flips the mode back.  Only
            # the asset mode is latched: bus energy and the delivery ledger
            # keep the values electrical.step already balanced.
            for name in ('critical', 'ordinary'):
                if state[f'{name}_loads']['mode'] == 'CUT':
                    loads[name] = dict(loads[name], mode='CUT')
        except Rejection as error:
            return None, error.code
        next_state = dict(state)
        next_state.update(floats=body, moorings=cable, cylinders=cylinder,
                          accumulators=tank, buses=bus,
                          critical_loads=loads['critical'], ordinary_loads=loads['ordinary'])
        detail = dict(tank_v=tank['v'], G=str(gen['G']), bus_S=str(bus['S']),
                      critical=loads['critical']['mode'],
                      ordinary=loads['ordinary']['mode'])
        return next_state, detail

    # -- maintenance / mode changes ---------------------------------------

    def change_fact(self, fact, payload):
        if self.envelope is not None:
            self.envelope_change(fact, payload)
            return
        survivors = {}
        for branch in self.branches:
            state, detail = self.apply_change(branch.state, fact['command'], payload)
            if state is None:
                self.dead.append(dict(version=fact['version'], command=fact['command'],
                                      reason=detail))
                continue
            trace = branch.trace + [dict(version=fact['version'], command=fact['command'],
                                         detail=detail)]
            candidate = Branch(state, branch.interpretations, trace)
            survivors.setdefault(candidate.key(), candidate)
        self.branches = list(survivors.values())
        if fact['command'] == 'bus rearm' and self.branches:
            self.record_rearm(fact, payload)

    def apply_change(self, state, command, payload):
        state = json.loads(dump(state))
        mode, action = command.split()
        if command == 'float resume':
            locked = state['cylinders'] is not None and state['cylinders']['locked']
            try:
                after = heave.resume(state['floats'], payload, locked)
            except Rejection as error:
                return None, error.code
            return dict(state, floats=after), dict(after_mode=after['mode'])
        if mode == 'hydraulic':
            before = state['cylinders']
            try:
                if action == 'fault':
                    after = hydraulics.fault(before, payload)
                else:
                    after = hydraulics.repair(before, payload)
            except Rejection as error:
                return None, error.code
            return dict(state, cylinders=after), dict(valve=after['valve'],
                                                       locked=after['locked'])
        # bus rearm
        try:
            after, required = electrical.rearm(state['buses'], state['critical_loads'],
                                               state['ordinary_loads'], payload)
        except Rejection as error:
            return None, error.code
        table = f"{after['name']}_loads"
        next_state = dict(state)
        next_state[table] = after
        return next_state, dict(load=after['name'], required=str(required),
                                reserve=state['buses']['S'])

    def record_rearm(self, fact, payload):
        load = payload['load']
        modes = {branch.state[f'{load}_loads']['mode'] for branch in self.branches}
        self.evidence.append(dict(
            kind='successful_rearm', version=fact['version'], tick=fact['tick'],
            request_id=fact['request_id'], load=load,
            basis=(f"版本 {fact['version']}（拍 {fact['tick']}）已受理的 bus rearm "
                   f"成功回执只能在 {load} 组处于 CUT 时产生；因此该事实排除了"
                   "此操作本会被拒绝（LOAD_NOT_CUT）的全部请求量解释，"
                   "且重接后只有再次获准才能改变该状态。")))

    # -- envelope physics --------------------------------------------------

    def envelope_step(self, tick, payload, values):
        env = self.envelope
        fc = self.config['float']
        body, cable, frame = heave.step(fc, json.loads(next(iter(env.floats))),
                                        json.loads(next(iter(env.moorings))), payload, False)
        env.floats = {dump(body)}
        env.moorings = {dump(cable)}
        hc = self.config['hydraulic']
        d, A, parked = frame['d'], frame['A'], body['mode'] == 'PARKED'
        variants = env.cylinder_variants()
        pump_ends = []
        cylinders = set()
        for cylinder in variants:
            for v in (env.v_low, env.v_high):
                tank = hydraulics.accumulator(hc, v)
                pumped_cylinder, pumped, _pumping = hydraulics.pump(
                    hc, cylinder, tank, d, A, parked)
                cylinders.add(dump(pumped_cylinder))
                pump_ends.append(pumped['v'])
        env.cylinders = cylinders
        v_after_lo, v_after_hi = min(pump_ends), max(pump_ends)
        finals, g_values = [], []
        for cylinder in env.cylinder_variants():
            for v in (v_after_lo, v_after_hi):
                tank = hydraulics.accumulator(hc, v)
                for g in values:
                    end, generation = hydraulics.generate(hc, cylinder, tank, g,
                                                          parked or cylinder['locked'])
                    finals.append(end['v'])
                    g_values.append(exact(generation['G']))
        env.v_low, env.v_high = min(finals), max(finals)
        g_lo, g_hi = min(g_values), max(g_values)
        env.trace.append(dict(tick=tick, g_values=sorted(set(values)),
                              tank_v=[env.v_low, env.v_high],
                              G=[str(g_lo), str(g_hi)]))

        bc = self.config['bus']
        cap = exact(bc['Smax'])
        critical_demand = exact(bc['critical'])
        ordinary_demand = exact(bc['ordinary'])
        new_s_lo = max(0, env.s_low + g_lo - critical_demand
                       - (ordinary_demand if 'ON' in env.ordinary_modes else 0))
        new_s_hi = min(cap, env.s_high + g_hi)
        env.s_low, env.s_high = new_s_lo, new_s_hi
        # CUT is sticky across physical steps: only an accepted rearm fact can
        # restore ON, so recovered generation never removes the CUT possibility.
        if 'ON' in env.critical_modes and env.s_low < critical_demand:
            env.critical_modes.add('CUT')
        if ordinary_demand == 0:
            env.ordinary_modes = {'DISABLED'}
        elif 'ON' in env.critical_modes and 'CUT' in env.critical_modes:
            env.ordinary_modes.update({'ON', 'CUT'})
        elif 'CUT' in env.critical_modes:
            env.ordinary_modes = {'CUT'}
        env.interpretations.setdefault(tick, set()).update(values)

    def envelope_change(self, fact, payload):
        env = self.envelope
        command = fact['command']
        mode, action = command.split()
        if command == 'float resume':
            updated = set()
            for text in env.floats:
                body = json.loads(text)
                try:
                    after = heave.resume(body, payload,
                                         any(json.loads(c)['locked']
                                             for c in env.cylinders))
                except Rejection:
                    continue
                updated.add(dump(after))
            if not updated:
                self.envelope_incompatible(fact, 'float resume 在全部包络状态下均不可受理')
                return
            env.floats = updated
            return
        if mode == 'hydraulic':
            updated = set()
            for text in env.cylinders:
                cylinder = json.loads(text)
                try:
                    after = (hydraulics.fault(cylinder, payload) if action == 'fault'
                             else hydraulics.repair(cylinder, payload))
                except Rejection:
                    continue
                updated.add(dump(after))
            if not updated:
                self.envelope_incompatible(fact, f'{command} 在全部包络状态下均不可受理')
                return
            env.cylinders = updated
            return
        # bus rearm: a committed successful rearm must be possible in every
        # surviving state, otherwise the evidence is incompatible.
        load = payload['load']
        modes = env.critical_modes if load == 'critical' else env.ordinary_modes
        if 'ON' in modes and 'CUT' not in modes:
            self.envelope_incompatible(
                fact, f'已受理的 bus rearm({load}) 要求该组处于 CUT，'
                      '但包络内全部状态均为 ON；成功回执与争议输入不相容。')
            return
        if 'CUT' not in modes:
            self.envelope_incompatible(fact, f'bus rearm({load}) 在包络内无 CUT 状态可受理')
            return
        reserve_needed = self.envelope_required_reserve(load)
        if env.s_low >= reserve_needed and modes == {'CUT'}:
            if load == 'critical':
                env.critical_modes = {'ON'}
                if exact(self.config['bus']['ordinary']) == 0:
                    env.ordinary_modes = {'DISABLED'}
            else:
                env.ordinary_modes = {'ON'}
            self.evidence.append(dict(
                kind='successful_rearm', version=fact['version'], tick=fact['tick'],
                request_id=fact['request_id'], load=load,
                basis=(f"版本 {fact['version']}（拍 {fact['tick']}）的成功 bus rearm 回执在"
                       "包络下界电量下仍满足储备要求，排除了该组本为 ON 的解释。")))
        else:
            # Cannot prove the rearm in every state: keep both modes as a sound
            # over-approximation rather than trusting a single replayed path.
            if load == 'critical':
                env.critical_modes = {'ON', 'CUT'}
            else:
                env.ordinary_modes = {'ON', 'CUT'}
        env.trace.append(dict(version=fact['version'], command=command,
                              critical_modes=sorted(env.critical_modes),
                              ordinary_modes=sorted(env.ordinary_modes)))

    def envelope_required_reserve(self, load):
        bc = self.config['bus']
        required = exact(bc[load])
        if load == 'critical' and 'ON' in self.envelope.ordinary_modes:
            required += exact(bc['ordinary'])
        return required

    def envelope_incompatible(self, fact, reason):
        entry = dict(version=fact['version'], command=fact['command'], reason=reason)
        self.dead.append(entry)
        self.envelope = None
        self.branches = []

    # -- result assembly ---------------------------------------------------

    def envelope_result(self):
        env = self.envelope
        if env.critical_modes == {'ON'}:
            basis = (f"逐条推演在第 {STATE_LIMIT + 1} 种具体物理状态出现前归并为保守包络；"
                     f"包络内油量 {env.v_low}–{env.v_high} L、母线电量 "
                     f"{env.s_low}–{env.s_high} J，关键组在全部已提交事实上均满足"
                     "接通需求，无任何相容解释允许其 CUT。")
            return self.result('ON', 'conservative_envelope', basis)
        if env.critical_modes == {'CUT'}:
            basis = ("保守包络内的全部相容状态均显示关键组 CUT，且不存在成功重接事实；"
                     "切除后只有获准重接才能恢复接通。")
            return self.result('CUT', 'conservative_envelope', basis)
        basis = ("保守包络同时允许关键组 ON 与 CUT，现有已受理事实不足以排除其中之一；"
                 "需要成功重接回执或独立现场确认。")
        return self.result('UNVERIFIED', 'conservative_envelope', basis)

    def incompatible_result(self):
        return self.result('INCOMPATIBLE', 'concrete',
                           "两份争议请求量下均不存在与全部已提交事实相容的结算轨迹；"
                           "证据本身不相容，需重新核对原始报送。",
                           dead=self.dead)

    def result(self, conclusion, method, basis, dead=None):
        head = self.db.execute('SELECT version, tick FROM scenes WHERE scene_id=?',
                               (self.scene,)).fetchone()
        return dict(
            scene_id=self.scene,
            head_version=head['version'], head_tick=head['tick'],
            disputed_ticks=self.disputed,
            interpretations={str(tick): sorted(set(values))
                             for tick, values in self._interpretations().items()},
            critical_state=conclusion,
            method=method,
            basis=basis,
            evidence=self.evidence,
            concrete_states=(None if self.envelope is not None
                             else len({branch.key() for branch in self.branches})),
            state_limit=STATE_LIMIT,
            state_envelope=(None if self.envelope is None else dict(
                tank_v=[self.envelope.v_low, self.envelope.v_high],
                bus_S=[str(self.envelope.s_low), str(self.envelope.s_high)],
                critical_modes=sorted(self.envelope.critical_modes),
                ordinary_modes=sorted(self.envelope.ordinary_modes))),
            rejected_branches=(dead if dead is not None else self.dead),
            traces=(None if self.envelope is not None
                    else [branch.trace for branch in self.branches]),
            envelope_log=(None if self.envelope is None else self.envelope.trace))

    def _interpretations(self):
        if self.envelope is not None:
            return self.envelope.interpretations
        joined = {}
        for branch in self.branches:
            for tick, value in branch.interpretations.items():
                joined.setdefault(tick, set()).add(value)
        return joined
