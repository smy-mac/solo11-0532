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

`init` 建立模式版本 1。写命令也可从新的数据库文件启动。`demo` 在 `demo/` 命名空间执行四条演练的正常与恢复分支。同库重复运行会重放固定身份的回执。审计可在 `audit` 后加场景 ID 以缩小范围。

联合场景可选登记关键组和普通组的正吸合耗能：`bus.close_critical`、`bus.close_ordinary`，省缺记 0。未登记的旧场景照常运行，只是没有可试合的接触器。母线状态随配置保存这两个值。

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
| `joint step` | `h`、`F`、`g`，可选 `g_trial` |
| `joint plan` | `forecast` 数组，每项 `h`、`F`、`g`；可选 `preference`、`horizon` |
| `float step` | `h`、`F` |
| `hydraulic step` | `source` 台架来源、`d` 有符号位移、`A` 可用机械能、`g` 请求放液量 |
| `bus step` | `source` 台架来源、`G` 外部注入的直流能量 |
| `float resume` | `generation` 停泊代次 |
| `hydraulic fault` | `valve` 为 `INLET_STUCK` 或 `RELIEF_STUCK` |
| `hydraulic repair` | `evidence_id`、`repair_generation`、`lock_generation`、当前故障 `valve`、`bench_passed` 为 `true` |
| `bus rearm` | `load` 为 `critical` 或 `ordinary` |

`joint plan` 是只读入口，仍需 `scene_id`、`request_id` 与非负 `expected_version`，但与其它命令不同，它不推进版本、拍号或回执。

物理拍属于创建时选择的模式。联合拍的机械和电能交付取自同拍上游分录。联合场景仍可通过资产入口办理维修、脱泊和重接。`show SCENE` 返回当前配置、期初、资产状态和历史。`--tick N` 筛选历史，`--request ID` 查询原命令载荷与回执，也可查询创建失败留下的回执。一次断供可从 `supply_entries` 沿同拍上游键经母线、发电、泵送与升沉追到 `samples` 中的波浪证据；试合拍另可从 `trial_entries` 的上游键追到同拍供电分录。

整数参数只接受 JSON 整数。其余数值输入接受 JSON 整数或最多六位小数的十进制字符串。浮点、指数、非有限数与重复键会导致 `INPUT_ERROR`。输出和派生持久量以 `Fraction` 精确结算并存为既约字符串对，例如 `19.5 J` 是 `["39","2"]`。拍区间为 `[tick,tick+1)`，有效拍号 `0…9999`。坐标用 mm，力用 N，排量用 L，压力用 kPa，能量用 J。`1 N·mm = 1/1000 J`，`1 kPa·L = 1 J`，`1 V·A·s = 1 J`，`Wh = J/3600`。

| 段 | 字段和校验 |
| --- | --- |
| `float` | `Z` 在 1–1000，`z` 在 `[-Z,Z]`，`s` 在 `[0,Z]`，`H` 在 1–1000，`C` 在 `[0,H)`。上述均为整数。`0 < K <= 1000000` N/mm |
| `hydraulic` | `L,M` 各在 1–1000，`M < V0 <= 10000`，`x` 在 `[0,L]`，`v` 在 `[0,M]`，上述均为整数。`Pa,P0,k,V` 为正，`Imax` 非负，`0 < eta <= 1` |
| `bus` | `Smax > 0`，`0 <= S <= Smax`，`critical > 0`，`ordinary >= 0`。可选 `close_critical`、`close_ordinary` 为非负吸合耗能。负载功率用 W |
| 拍输入 | `h` 在 ±1000，`F` 在 ±1000000，台架 `d` 在 ±2000，`g` 在 0–1000，均为整数。台架 `A,G` 非负 |

压力参数、电压、电流限制、母线容量、负载功率和台架输入能量的参数上界为 `10^9`。负载期初为 `ON`，零功率普通组固定为 `DISABLED`。期初张力、气压和气囊能量由给定坐标及油量派生。

## 结算与交班

- 浮子用钳位后的波面坐标求位移。波功为 `F*d/1000`，系缆伸长为 `max(0,z-s)`，张力为 `K*伸长`，弹簧能为 `K*伸长²/2000`。波功减弹簧能增量才交给缸。停泊触发拍和后续泊中拍冻结运动与发电，母线照常结算。两次连续平静拍后才可按当前代次手动脱泊，联合场景还要求液压未闭锁。
- 活塞坐标限制在 `[0,L]`，每 1 mm 正行程对应 1 L 候选排量。气囊容积为 `V0-v`，绝对压为 `Pa+P0+k*v`，可用能量为 `E(v)=P0*v+k*v²/2`。泵送选择机械能承担得起的最大整数排量。超过液量上界的部分按满压差 `P0+k*M` 泄压。泄压阀卡闭遇实际候选溢流则撤销当拍泵送并闭锁。维修不改变油量或活塞位置。
- 发电选择满足 `eta*(E(v2)-E(v2-m)) <= V*Imax` 的最大整数放液量。未放液量留在蓄能器。母线按关键组、普通组优先级全额供给或切断，再存入容量允许的余额。重接检查下一拍全部 `ON` 负载的总需求，只改变接通状态。`bus rearm` 只看拍初库存，不因试合而缩短储备要求。
- `joint step` 可选 `g_trial` 为 `critical`、`ordinary`、`both` 或 `wait`（省缺为 `wait`）。只能试合当前为 `CUT` 的组，普通组单独试合要求关键组已接通；所涉组必须登记了正的吸合耗能。拍初先从母线库存付清接触器耗能，并保留所有原已接通组这一拍的全部需求；过不了就整笔拒绝 `INSUFFICIENT_CLOSING_ENERGY`，不消费样本、不推进拍号，后续可用新请求身份重报。拍初过关则照常推进升沉、液压与发电，`wave_energy/hydraulics.py` 只看油量、电流上限和停泊或闭锁算发电，再由母线用扣除吸合后的库存加当拍实得电量先供关键组。付不起整拍用电的试合组仍是 CUT，关键组没供上时普通组也不能接回。吸合既然发生就记入 `trial_entries`，即使一组也没接回。联合总账把吸合耗能列为当期耗散，母线与联合能量平衡都对得上。
- `joint plan` 从当前版本送一份至多六拍（`forecast` 长度不超过 6）的只读试排，逐拍给出 `h`、`F`、`g`，末拍即交班期限。`horizon` 可把期限缩到较早的拍。查询回答能否在期限拍让两组都接通并得到整拍供电；能办就返回一条逐拍可报送的安排 `plan`，每项列出 `tick`、`action`、`g`、`G`（当拍实得发电）、`attempted`（吸合耗能）、`picked_up`（实际接回的组）、`bus_after`、`oil_after` 及两组状态。试排与实际结算走同一路径，把上一拍的油量、母线存量和负载状态带进下一拍，只采用动作合法且每次试合都能按预报成功的安排；找不到就 `feasible=false`。试排本身不吸合、不推进，也不写回执。实办用当前版本和实际样本结算，预报只作排期依据，不是供电凭证。
- 有多条可行安排时按 `preference` 选取并在查询结果中标出。`critical_first`（省缺）先让关键组尽早恢复，再找普通组机会；`bus_first` 先让整条母线尽早恢复。两者都满足同一交班条件，差别在于关键组是否少获供首拍。为 `bus_first` 时常需首拍等候、次拍同时吸合；若期限只容得下一次等候，它仍能找到该安排。
- 浮子、泵送、发电、母线分别检查能量守恒。联合拍另对波功、三类期初库存、期末库存、供电及全部耗散作总核对。分录分别保留机械滑差、泄压、发电损耗、弃能和各负载供给。事务失败不会消费样本或推进时钟。

例如，`demo/inlet-normal` 第 0 拍记录 `RETENSION`，`A=["39","2"]`、储液 2 L 时 `E=["8","1"]`、`G=["5","1"]`，两组实供分别为 `["2","1"]` 和 `["3","1"]`。`demo/relief-recovery` 第 0 拍候选溢流 2 L，`RELIEF_LOCKOUT` 令实泄压为零，保留 2 L 和 106 kPa。`demo/storm-recovery` 第 0 拍停泊且发电为零，期初 3 J 恰好撑一拍。`demo/trial-normal` 前两拍把两组切在母线 3 J、罐中 2 L；第 0、1 拍放液 0、1，次拍发 8 J、溢出 5 J。此后预报三拍放液 0、1、1 发电 0、5、2 J：`critical_first` 首拍试合关键组、第三拍试合普通组；`bus_first` 首拍等候、第二拍同时试合。`demo/trial-recovery` 在第二拍实报试合 `g=0`，两只接触器各自吸合、两组仍 CUT、母线剩 1 J，随后原 `bus rearm` 因储备不足被拒，再报 `g=1` 发电 5 J 把母线充回 3 J。`joint plan` 的期限缩短与落空结果由 unittest 覆盖，不预置为回执。

| 观察位置 | 理由码或结果 |
| --- | --- |
| 参数或场景错误 | `INVALID_FIELDS`、`INVALID_INTEGER`、`INVALID_DECIMAL`、`OUT_OF_RANGE`、`INVALID_ID`、`INVALID_OBJECT`、`SCENE_NOT_FOUND`、`SCENE_EXISTS`、`ASSET_NOT_FOUND`、`WRONG_STEP_OWNER` |
| 时序与身份 | `VERSION_CONFLICT`、`LATE_TICK`、`SKIPPED_TICK`、`REQUEST_CONFLICT`、`EVIDENCE_CONFLICT` |
| 升沉与脱泊 | `NEGATIVE_WAVE_WORK`、`INSUFFICIENT_MOORING_WORK`、`PARK_GENERATION_MISMATCH`、`NOT_READY_TO_RESUME`、`HYDRAULIC_LOCKED` |
| 泵送分录 | `ACCEPTED`、`ENERGY_LIMIT`、`INLET_STUCK`、`RELIEF_LOCKOUT`、`LOCKED`、`PARKED` |
| 维修 | `INVALID_FAULT`、`VALVE_ALREADY_FAULTED`、`REPAIR_GENERATION_MISMATCH`、`NO_ACTIVE_FAULT`、`REPAIR_CHECK_REQUIRED` |
| 发电请求未满足 | `INSUFFICIENT_OIL`、`CURRENT_LIMIT`、`PARKED`、`LOCKED` |
| 供电与重接 | `SUPPLIED`、`INSUFFICIENT_ENERGY`、`CRITICAL_CUT`、`CUT`、`DISABLED`、`UNKNOWN_LOAD`、`LOAD_NOT_CUT`、`CRITICAL_NOT_ON`、`INSUFFICIENT_RESERVE` |
| 试合与试排 | `UNKNOWN_TRIAL`、`TRIAL_UNAVAILABLE`、`INSUFFICIENT_CLOSING_ENERGY`、`TRIAL_CLOSED`、`INVALID_FORECAST`、`INVALID_PREFERENCE`、`INVALID_HORIZON` |
| 查询与运行 | `RECEIPT_NOT_FOUND`、`INTERNAL_INVARIANT`、`STORAGE_ERROR`、`AUDIT_MISMATCH` |

成功写入从提交后返回。非物理变更推进版本但保持拍号。相同请求同文优先返回原回执。接受过的样本或维修证据可换身份重放原回执，前提是除版本与请求身份外的载荷一致。业务拒绝留下可查询的回执。改正后的载荷应使用新请求身份。审计在临时 SQLite 库重放已提交事实，比较期初配置、投影和分录，定位首个不符对象及拍号。`trial_entries` 保留每次试合的接触器耗能、实际接回的组和两组当拍状态；拒绝的试合不落盘，可从 `facts` 中的原样本重放。`joint plan` 不改变版本、拍号、样本或回执，审计跳过它。

## 首版以外的方向

可另行扩展多浮子相互作用、耦合多自由度运动、疲劳累积、温度相关气囊模型、时变海况预测、实际负载曲线、多储能单元调度，以及多孤岛互济。首版仅实现上述固定拍教学模型。
