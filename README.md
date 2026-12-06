# 潮簧 · 波浪能浮子的取能与孤岛供电演练器

潮簧供虚构海试教学组离线交班。模型包含一个升沉自由度、一根弹性系缆、一只单作用缸、一只气囊蓄能器、一台发电机，以及具有关键组和普通组的储能母线。样本全部为合成数据。禁止用于真实设施控制、工程设计、现场操作或合规判断。

## 启动

从仓库根使用 Python 3.11+，仅需标准库和 SQLite。以下命令把运行产物留在临时目录。

```bash
D=$(mktemp -d)
python3 -B -m wave_energy --help
python3 -B -m wave_energy --db "$D/wave.sqlite" init
python3 -B -m wave_energy --db "$D/wave.sqlite" demo > "$D/handover.json"
python3 -B -m wave_energy --db "$D/wave.sqlite" joint show demo/relief-recovery --tick 0
python3 -B -m wave_energy --db "$D/wave.sqlite" audit
python3 -B -m unittest discover -s tests -v
```

`init` 建立模式版本 1。写命令也可从新的数据库文件启动。`demo` 在 `demo/` 命名空间执行三条演练的正常与恢复分支。同库重复运行会重放固定身份的回执。审计可在 `audit` 后加场景 ID 以缩小范围。

每种台架都有可直接提交的期初和首拍。

```bash
for bench in float hydraulic bus; do
  python3 -B -m wave_energy --db "$D/wave.sqlite" "$bench" create --input "fixtures/$bench-create.json"
  python3 -B -m wave_energy --db "$D/wave.sqlite" "$bench" step --input "fixtures/$bench-step.json"
  python3 -B -m wave_energy --db "$D/wave.sqlite" "$bench" show "bench/$bench/normal"
done
```

`fixtures/` 中 `*-normal.json` 和 `*-recovery.json` 为命令序列。顺序抽取每项 `input` 为独立本地 JSON 文件，再按该项 `command` 提交。`reject` 标明该步预期的拒绝码。`handover.json` 采用同一格式，按六个联合场景分组。自建联合演练时，先 `joint create`，再从 `tick=0` 提交 `joint step`。报告、维修、脱泊、重接分别走各资产入口。

## 命令与字段

所有写命令共有非空字符串 `scene_id`、`request_id` 和非负整数 `expected_version`。创建时填 0，成功后版本为 1。物理步另需 `tick` 和场景内唯一的 `sample_id`。只允许表中适用字段。

| 命令 | 额外字段 |
| --- | --- |
| `joint create` | `config` 对象内包含 `float`、`hydraulic`、`bus` 三段 |
| `float create` / `hydraulic create` / `bus create` | `config` 对象内仅含对应段 |
| `joint step` | `h`、`F`、`g`；场景已签保供单时按单内前缀策略执行事先决定的派票/留空，并校验样本与尚可能序列相符 |
| `shift sign`（别名 `joint shift`、`joint shift-sign`） | `sheet_id`、`horizon`、`sequences`（≤4 份完整 `h/F/g` 序列）、`tickets`（≤6 张具名票及首末拍）、可选 `preference` |
| `shift show SCENE` | 查询保供单、核定保底张数、下一拍决定及所依据的已报前缀；`joint show` 的 `shift` 段同内容 |
| `float step` | `h`、`F` |
| `hydraulic step` | `source` 台架来源、`d` 有符号位移、`A` 可用机械能、`g` 请求放液量 |
| `bus step` | `source` 台架来源、`G` 外部注入的直流能量 |
| `float resume` | `generation` 停泊代次 |
| `hydraulic fault` | `valve` 为 `INLET_STUCK` 或 `RELIEF_STUCK` |
| `hydraulic repair` | `evidence_id`、`repair_generation`、`lock_generation`、当前故障 `valve`、`bench_passed` 为 `true` |
| `bus rearm` | `load` 为 `critical` 或 `ordinary` |

物理拍属于创建时选择的模式。联合拍的机械和电能交付取自同拍上游分录。联合场景仍可通过资产入口办理维修、脱泊和重接。`show SCENE` 返回当前配置、期初、资产状态和历史。`--tick N` 筛选历史，`--request ID` 查询原命令载荷与回执，也可查询创建失败留下的回执。一次断供可从 `supply_entries` 沿同拍上游键经母线、发电、泵送与升沉追到 `samples` 中的波浪证据。

整数参数只接受 JSON 整数。其余数值输入接受 JSON 整数或最多六位小数的十进制字符串。浮点、指数、非有限数与重复键会导致 `INPUT_ERROR`。输出和派生持久量以 `Fraction` 精确结算并存为既约字符串对，例如 `19.5 J` 是 `["39","2"]`。拍区间为 `[tick,tick+1)`，有效拍号 `0…9999`。坐标用 mm，力用 N，排量用 L，压力用 kPa，能量用 J。`1 N·mm = 1/1000 J`，`1 kPa·L = 1 J`，`1 V·A·s = 1 J`，`Wh = J/3600`。

| 段 | 字段和校验 |
| --- | --- |
| `float` | `Z` 在 1–1000，`z` 在 `[-Z,Z]`，`s` 在 `[0,Z]`，`H` 在 1–1000，`C` 在 `[0,H)`。上述均为整数。`0 < K <= 1000000` N/mm |
| `hydraulic` | `L,M` 各在 1–1000，`M < V0 <= 10000`，`x` 在 `[0,L]`，`v` 在 `[0,M]`，上述均为整数。`Pa,P0,k,V` 为正，`Imax` 非负，`0 < eta <= 1` |
| `bus` | `Smax > 0`，`0 <= S <= Smax`，`critical > 0`，`ordinary >= 0`。负载功率用 W |
| 拍输入 | `h` 在 ±1000，`F` 在 ±1000000，台架 `d` 在 ±2000，`g` 在 0–1000，均为整数。台架 `A,G` 非负 |

压力参数、电压、电流限制、母线容量、负载功率和台架输入能量的参数上界为 `10^9`。负载期初为 `ON`，零功率普通组固定为 `DISABLED`。期初张力、气压和气囊能量由给定坐标及油量派生。

## 结算与交班

- 浮子用钳位后的波面坐标求位移。波功为 `F*d/1000`，系缆伸长为 `max(0,z-s)`，张力为 `K*伸长`，弹簧能为 `K*伸长²/2000`。波功减弹簧能增量才交给缸。停泊触发拍和后续泊中拍冻结运动与发电，母线照常结算。两次连续平静拍后才可按当前代次手动脱泊，联合场景还要求液压未闭锁。
- 活塞坐标限制在 `[0,L]`，每 1 mm 正行程对应 1 L 候选排量。气囊容积为 `V0-v`，绝对压为 `Pa+P0+k*v`，可用能量为 `E(v)=P0*v+k*v²/2`。泵送选择机械能承担得起的最大整数排量。超过液量上界的部分按满压差 `P0+k*M` 泄压。泄压阀卡闭遇实际候选溢流则撤销当拍泵送并闭锁。维修不改变油量或活塞位置。
- 发电选择满足 `eta*(E(v2)-E(v2-m)) <= V*Imax` 的最大整数放液量。未放液量留在蓄能器。母线按关键组、普通组优先级全额供给或切断，再存入容量允许的余额。重接检查下一拍全部 `ON` 负载的总需求，只改变接通状态。
- 浮子、泵送、发电、母线分别检查能量守恒。联合拍另对波功、三类期初库存、期末库存、供电及全部耗散作总核对。分录分别保留机械滑差、泄压、发电损耗、弃能和各负载供给。事务失败不会消费样本或推进时钟。

例如，`demo/inlet-normal` 第 0 拍记录 `RETENSION`，`A=["39","2"]`、储液 2 L 时 `E=["8","1"]`、`G=["5","1"]`，两组实供分别为 `["2","1"]` 和 `["3","1"]`。`demo/relief-recovery` 第 0 拍候选溢流 2 L，`RELIEF_LOCKOUT` 令实泄压为零，保留 2 L 和 106 kPa。`demo/storm-recovery` 第 0 拍停泊且发电为零，期初 3 J 恰好撑一拍。

| 观察位置 | 理由码或结果 |
| --- | --- |
| 参数或场景错误 | `INVALID_FIELDS`、`INVALID_INTEGER`、`INVALID_DECIMAL`、`OUT_OF_RANGE`、`INVALID_ID`、`INVALID_OBJECT`、`SCENE_NOT_FOUND`、`SCENE_EXISTS`、`ASSET_NOT_FOUND`、`WRONG_STEP_OWNER` |
| 时序与身份 | `VERSION_CONFLICT`、`LATE_TICK`、`SKIPPED_TICK`、`REQUEST_CONFLICT`、`EVIDENCE_CONFLICT` |
| 升沉与脱泊 | `NEGATIVE_WAVE_WORK`、`INSUFFICIENT_MOORING_WORK`、`PARK_GENERATION_MISMATCH`、`NOT_READY_TO_RESUME`、`HYDRAULIC_LOCKED` |
| 泵送分录 | `ACCEPTED`、`ENERGY_LIMIT`、`INLET_STUCK`、`RELIEF_LOCKOUT`、`LOCKED`、`PARKED` |
| 维修 | `INVALID_FAULT`、`VALVE_ALREADY_FAULTED`、`REPAIR_GENERATION_MISMATCH`、`NO_ACTIVE_FAULT`、`REPAIR_CHECK_REQUIRED` |
| 发电请求未满足 | `INSUFFICIENT_OIL`、`CURRENT_LIMIT`、`PARKED`、`LOCKED` |
| 供电与重接 | `SUPPLIED`、`INSUFFICIENT_ENERGY`、`CRITICAL_CUT`、`CUT`、`DISABLED`、`UNKNOWN_LOAD`、`LOAD_NOT_CUT`、`CRITICAL_NOT_ON`、`INSUFFICIENT_RESERVE` |
| 班次保供单 | `SHIFT_SHEET_EXISTS`、`SHIFT_LOADS_NOT_ON`、`SHIFT_PLAN_INFEASIBLE`、`SHIFT_SEQUENCE_MISMATCH`、`SHIFT_SHEET_NOT_FOUND` |
| 查询与运行 | `RECEIPT_NOT_FOUND`、`INTERNAL_INVARIANT`、`STORAGE_ERROR`、`AUDIT_MISMATCH` |

成功写入从提交后返回。非物理变更推进版本但保持拍号。相同请求同文优先返回原回执。接受过的样本或维修证据可换身份重放原回执，前提是除版本与请求身份外的载荷一致。业务拒绝留下可查询的回执。改正后的载荷应使用新请求身份。审计在临时 SQLite 库重放已提交事实，比较期初配置、投影和分录，定位首个不符对象及拍号。

## 班次保供单（`wave_energy/shift_supply.py`）

值班员要在收到本拍放液回报之前决定是否给普通组派活。对已创建的联合场景可签一张**班次保供单**：它覆盖从签单时当前拍开始的连续 `horizon`（1–6）拍，携带至多 4 份班前给定的完整备选样本序列（每份是等长的 `{h,F,g}` 序列，值班员不能改动，也不能跨序列拼接片段）和至多 6 张具名作业票（每张给绝对拍号窗口 `first_tick`/`last_tick`，首末均可用，窗口必须落在覆盖区间内）。签单时关键组与普通组都必须处于 `ON`。

```bash
python3 -B -m wave_energy --db "$D/wave.sqlite" shift sign --input shift-sign.json
python3 -B -m wave_energy --db "$D/wave.sqlite" shift show demo/shift
python3 -B -m wave_energy --db "$D/wave.sqlite" joint show demo/shift   # 结果中的 shift 段
```

`shift sign` 也可写成 `joint shift` 或 `joint shift-sign`；三种写法落同一条事实。签单载荷沿用公共字段 `scene_id`、`request_id`、`expected_version`，另需 `sheet_id`（可省略，默认 `sheet-<request_id>`）、`horizon`（可省略，取序列长度）、`sequences`、`tickets`，可选 `preference`（当前唯一稳定偏好 `EARLY`，默认值）。序列也接受 `[[h,F,g],...]` 简写，票的窗口字段也接受 `first`/`last`。

签单时用真实的 `heave`→`hydraulics`→`electrical` 结算链对每条候选路径逐拍精确仿真（油量、活塞位置、闭锁、母线余额与容量都原样参与），在**因果策略树**上优化：每个前缀节点只选一个动作（一张窗口内且未完工的票，或 `IDLE` 留空），该动作对所有在该节点分叉的下一条样本共用——截至上一拍实报相同的序列必须同决定。首要目标是最大化所有备选序列中完工数的最小值，即回执与查询中的核定 `guaranteed`（保底张数）；只有在保底张数相同的安排之间，才按“越早完工越优先”的稳定字典序偏好选择（逐拍跨序列完工总数按早拍优先编码比较，平手时留空优先、票按 `ticket_id` 字典序）。找不到能对所有序列守住每一拍关键供电的策略时拒绝 `SHIFT_PLAN_INFEASIBLE`。

签单只写保供单与策略，不耗油、不耗电、不推进拍号（版本照常 +1）。之后 `joint step` 仍提交原字段：系统先按已接纳前缀解析本拍**事先决定的动作**，再校验新来的 `(h,F,g)` 必须是某条仍可能成立序列的下一条样本；不符则业务拒绝 `SHIFT_SEQUENCE_MISMATCH`（回执带 `possible_sequences`），样本、油量、拍号与待办票全部回滚保留。校验通过后按决定结账：

- 派票：电气结算仍按关键组优先、母线容量与实得电量执行；只有普通组当拍收到整拍需求电量（`SUPPLIED`）时该票才完工，已完工票不重复计数；若电量不足，普通组按原规则被 `CUT`，之后须走原 `bus rearm ordinary` 重接手续。
- 留空（`IDLE`）：普通组当拍实供为零，台账理由记 `SHIFT_IDLE`，其接通状态 `ON` 原样保留，未用能量按母线容量存入或弃能。

`joint show` 与 `shift show` 的 `shift` 段给出核定保底张数、偏好、全部序列与票状态（`PENDING`/`COMPLETED`/`EXPIRED` 及完工拍）、已报前缀、`next_decision`（下一拍决定及其 `based_on_prefix`）和逐拍 `outcomes`（动作、接纳样本、仍可能序列、完工票、普通组实供与理由）；`joint step` 回执的 `shift` 段同样列出本拍动作与实际完工票，因此回执能看出实际完工的是哪张票。未签单的联合场景与原来完全一致地供电（`joint show` 的 `shift` 为 `null`，step 回执无 `shift` 段）。每个场景至多一张保供单；重复签单返回 `SHIFT_SHEET_EXISTS`，相同请求同文仍走原回执。审计在临时库按事实重放签单与全部逐拍完工（`shift_sheets`、`shift_outcomes` 纳入投影比对）。

验收样例（仓库回归 `tests/test_shift_supply.py` 全部覆盖）：浮子零位且各拍 `h=F=0`，油罐期初 3 L（`M=3,V0=10,Pa=100,P0=1,k=2`，缸 `L=2,x=0`，发电机 `V=10,Imax=1,eta=1`），母线期初/容量 2 J、两组各 2 J；三拍序列 `g=(1,0,1)` 与 `(0,1,1)` 的实际发电正是 `(6,0,4)` 与 `(0,6,4)` J，三张票各限当拍。事后全知可各办两张，但一张可执行的因果单只能保底一张：签出首拍 `IDLE`——第一种实报下首拍余电只存下 2 J、第二拍仅够关键组，末拍办 `t2`（共 1 张）；第二种实报下首拍后即分辨，第二拍办 `t1`、末拍办 `t2`（共 2 张）。另以母线 6 J、两拍零放液、仅末拍票的账验证：首拍留空后普通组未领电、仍 `ON`、母线余 4 J；关库重开后错报末拍 `g=1` 被拒且实绩/油量/待办票保留，换请求号补报 `g=0` 后末拍票在无重接操作下完工，重送已受理样本取回原回执。

## 首版以外的方向

可另行扩展多浮子相互作用、耦合多自由度运动、疲劳累积、温度相关气囊模型、时变海况预测、实际负载曲线、多储能单元调度，以及多孤岛互济。首版仅实现上述固定拍教学模型。
