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
| `joint step` | `h`、`F`、`g` |
| `float step` | `h`、`F` |
| `hydraulic step` | `source` 台架来源、`d` 有符号位移、`A` 可用机械能、`g` 请求放液量 |
| `bus step` | `source` 台架来源、`G` 外部注入的直流能量 |
| `float resume` | `generation` 停泊代次 |
| `hydraulic fault` | `valve` 为 `INLET_STUCK` 或 `RELIEF_STUCK` |
| `hydraulic repair` | `evidence_id`、`repair_generation`、`lock_generation`、当前故障 `valve`、`bench_passed` 为 `true` |
| `bus rearm` | `load` 为 `critical` 或 `ordinary` |
| `joint trim-open` | `target`、`stops`、`max_moves`、`budget`、`min_margin`（见“移位工单”） |
| `joint trim-move` | `to`（本次报告的下一个停靠整数高度，须在 `stops` 内） |
| `joint trim-close` | 无额外字段，按当前实绩交工 |
| `joint trim-query` | 输入仅需 `scene_id`，只读返回当前工单与推荐路线；`trim query` / `trim show SCENE` 为同义入口 |

`joint trim open`、`joint trim move`、`joint trim close` 三段式写法与顶层 `trim open/move/close` 等价；查询不写账、不推进版本。所有写命令仍共用 `scene_id`、`request_id`、`expected_version` 与相同的幂等/版本规则。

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

## 移位工单（绞车分次办理）

风暴后用绞车把仍处 `PARKED` 的浮子移到检修高度时，可用 `wave_energy/trim.py` 的移位工单把“核定路线”和“逐次实办”分开。工单只能在联合场景当前代次的 `PARKED` 浮子上开立，同一场景同时只有一张 `ACTIVE` 工单；交工（`joint trim-close`）后工单 `CLOSED`，方可再开下一张。工单与每次实移分别落入 `trim_orders`、`trim_moves` 表，`audit` 重放全部事实时一并重建并逐行比对。

开单字段：

| 字段 | 校验 |
| --- | --- |
| `target` | 目标整数高度，须在浮子 `[-Z,Z]` 内且包含于 `stops` |
| `stops` | 允许停靠的整数高度列表，1–6 个、去重保序，每个在 `[-Z,Z]` 内，必须含 `target` |
| `max_moves` | 最多移位次数，整数 1–6 |
| `budget` | 可用绞车功（J），非负整数或最多六位小数十进制串，按 `Fraction` 精确结算 |
| `min_margin` | 交工要求的最少正向行程 `L-x`（mm），整数 `0..L` |

查询（`joint trim-query`、`trim query`、`trim show SCENE`，以及 `joint show SCENE` 回执里的 `trim` 投影）从当前实账（浮子高度、活塞、油量、缆能、阀态）和工单已用实绩出发，枚举剩余次数与功预算内的全部完工路线。推荐依据固定为 `MIN_WORK`：先取整条续路的最低绞车功总和最小，再取移位次数最少，最后按停靠高度序列字典序，保证多次查询与审计重放得到同一推荐；回执给出 `basis`、实际选中的 `sequence`、`work`、交工余量 `margin=L-x` 以及全部合格路线。推荐只是班组的建议，实移可以报任意一条合格路线的下一个停靠高度。

每次 `joint trim-move` 只报 `to`：系统沿两段既有物理关系结算——缆能用 `heave.mooring` 的 `U(z)=K·max(0,z-s)²/2000`；活塞按 `x1=clamp(x+(to-z),0,L)` 钳位，正行程格数 `q=max(0,x1-x)` 对应整格泵送 `q` L，油量变为 `v+q`、入油增能 `ΔE=E(v+q)-E(v)`（`E(v)=P0·v+k·v²/2`）。该次最低绞车功为 `w=max(0, ΔU+ΔE)`；下行退回活塞但 `q=0`、不出油，若缆能释放有余量（`ΔU+ΔE<0`），余量记 `dissipation`（耗散），不退回工单预算。办理前提是阀 `HEALTHY`、缸未闭锁且 `M-v≥q`（蓄能器装得下整格油），不允许泄压凑动作；功超剩余预算拒办。受理前还会做前向可行性检查：本次动作之后必须仍存在一条在剩余次数/功内到达 `target` 且满足 `min_margin` 的续路，否则以 `TRIM_NO_ROUTE` 拒绝——例如 `min_margin=1` 时直达 1 mm 虽省工，却已无法用最后一次移位回到目标并取得余量，第一步即被拒；先到 2 mm 再退回仍可完工。

试算与查询绝不改账；受理一次实移只提交这一次的位移、缆/缸/罐状态和一条 `trim_moves` 记录，不会把路线后续动作提前过账。已用功、次数、张力、油量和活塞位置全部按实绩累计；中途可随时重新查询、改选路线。第一次被受理的移位会把浮子 `calm` 清零：开单前的连续平静记录不再作为脱泊依据，交工后必须重新收到连续两次 `h≤C` 的平静样本才能 `float resume`。移位不推进波浪拍号、不写 `samples`/波浪分录、不发电、不结算母线；能量与账簿在同一事务提交，拒绝或不变量失败会回滚整次位移，不留半次动作、不扣预算。相同 `request_id` 的重复实移返回原回执。

题设核对设备（`Z=3,s=1,K=2000,H=4,C=0`，`L=1,x=0`，`M=2,v=0,V0=10,Pa=100,P0=k=2`）在 `target=1、stops=[1,2]、max_moves=2、budget=4、min_margin=0` 下：`MIN_WORK` 推荐直达 `[1]`，最低绞车功 3 J，交工 `x=1,v=1`、余量 0；班组改办绕行 `[2,1]` 共耗 4 J（首步 4 J 中缆增能 1 J、入油增能 3 J；退回归零功并耗散 1 J），交工 `x=0,v=1`、余量 1。两本账合法交工并重新脱泊后，同报一拍 `h=2,F=6000,g=0`（自 `z=1` 到钳位波面 2）均有 `d=1,W=6,ΔU=1,A=5`；直达账 `x=1=L` 无正行程，`q=0`、罐仍 1 L，5 J 记机械滑差；绕行账 `x=0` 可泵 1 L，`q=1,B=5`，罐到 2 L、`E=8`。交工后的缆能（`U(1)=0`）作为当前库存进入下一拍，不会把移位期末的弹性能重复结算。回归见 `tests/test_trim.py`。

移位相关拒绝码：`TRIM_NOT_PARKED`（非 `PARKED` 浮子开单）、`TRIM_ORDER_EXISTS`（同场景已有活动工单）、`TRIM_NO_ACTIVE_ORDER`（无活动工单却报移/交工）、`TRIM_BAD_STOP`（`to` 不在允许停靠列表）、`TRIM_STOPS_MUST_INCLUDE_TARGET`、`TRIM_MOVES_EXHAUSTED`、`TRIM_BUDGET_EXCEEDED`、`TRIM_VALVE_FAULT`、`TRIM_LOCKED`、`TRIM_TANK_ROOM`、`TRIM_NO_ROUTE`（动作后无可行完工续路或查询无路线）、`TRIM_HANDOVER_NOT_MET`（交工未达目标高度或余量不足）、`TRIM_ORDER_NOT_FOUND`（查询不存在的工单）。

| 观察位置 | 理由码或结果 |
| --- | --- |
| 参数或场景错误 | `INVALID_FIELDS`、`INVALID_INTEGER`、`INVALID_DECIMAL`、`OUT_OF_RANGE`、`INVALID_ID`、`INVALID_OBJECT`、`SCENE_NOT_FOUND`、`SCENE_EXISTS`、`ASSET_NOT_FOUND`、`WRONG_STEP_OWNER` |
| 时序与身份 | `VERSION_CONFLICT`、`LATE_TICK`、`SKIPPED_TICK`、`REQUEST_CONFLICT`、`EVIDENCE_CONFLICT` |
| 升沉与脱泊 | `NEGATIVE_WAVE_WORK`、`INSUFFICIENT_MOORING_WORK`、`PARK_GENERATION_MISMATCH`、`NOT_READY_TO_RESUME`、`HYDRAULIC_LOCKED` |
| 泵送分录 | `ACCEPTED`、`ENERGY_LIMIT`、`INLET_STUCK`、`RELIEF_LOCKOUT`、`LOCKED`、`PARKED` |
| 维修 | `INVALID_FAULT`、`VALVE_ALREADY_FAULTED`、`REPAIR_GENERATION_MISMATCH`、`NO_ACTIVE_FAULT`、`REPAIR_CHECK_REQUIRED` |
| 发电请求未满足 | `INSUFFICIENT_OIL`、`CURRENT_LIMIT`、`PARKED`、`LOCKED` |
| 供电与重接 | `SUPPLIED`、`INSUFFICIENT_ENERGY`、`CRITICAL_CUT`、`CUT`、`DISABLED`、`UNKNOWN_LOAD`、`LOAD_NOT_CUT`、`CRITICAL_NOT_ON`、`INSUFFICIENT_RESERVE` |
| 查询与运行 | `RECEIPT_NOT_FOUND`、`INTERNAL_INVARIANT`、`STORAGE_ERROR`、`AUDIT_MISMATCH` |

成功写入从提交后返回。非物理变更推进版本但保持拍号。相同请求同文优先返回原回执。接受过的样本或维修证据可换身份重放原回执，前提是除版本与请求身份外的载荷一致。业务拒绝留下可查询的回执。改正后的载荷应使用新请求身份。审计在临时 SQLite 库重放已提交事实，比较期初配置、投影和分录，定位首个不符对象及拍号。

## 首版以外的方向

可另行扩展多浮子相互作用、耦合多自由度运动、疲劳累积、温度相关气囊模型、时变海况预测、实际负载曲线、多储能单元调度，以及多孤岛互济。首版仅实现上述固定拍教学模型。
