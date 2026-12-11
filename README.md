# 浮标流向聚合 · 单窗修订 · 补测排程（currentflow）

本地可重演的近海观测流向软件：把浮标合成的**方向角 + 正权重（信号强度）**
按固定时窗做环向加权聚合，给出可靠主导流向与可信强弱；支持晚到补传的
**单窗修订与不可变版本留底**；调度台联动**海区周航次额**与**临时禁航令**
正式签派补测任务，并保留任务—版次级审计依据。

验收由同一次本地演练 `./run_drill.sh`（等价 `python -m currentflow.acceptance`）
一键跑完三边，全部通过（34 项检查 + 8 项 pytest）。

## 快速运行

```bash
# 完整三边验收（约 20 秒，自动重建 /workspace/.drill/drill_scale.db）
./run_drill.sh
# 或
PYTHONPATH=. python3 -m currentflow.acceptance

# 仅跑快速单元套件
python3 -m pytest -q

# 仅跑规模腿（810k/12500，输出 @@SCALE_JSON@@ 指标）
PYTHONPATH=. python3 -m currentflow.acceptance --scale-worker
```

仅依赖 Python ≥ 3.10 标准库与 SQLite（`sqlite3`）；`pytest` 仅用于可选测试。
固定随机种子，合成数据逐次重演一致；每次演练删除并重建规模库。

## 实测验收指标（本机 1 CPU / Linux，2026-12-10）

| 闸门 | 要求 | 实测 | 余量 |
|---|---|---|---|
| 可靠方向 vs Decimal 90 位独立标尺环向偏差 | ≤ 1e-7° |  crafted 变换组 ≤ 1.4e-14°；810k 库 14 窗抽样最大 7.25e-14° | ≫ 10^6 |
| 不可靠区判定 | 准确、无方向 | 完全反向/界下样本全部 `UNRELIABLE` 且 `direction=NULL` | — |
| 整批汇总+调度连跑 3 遍（预热后，每遍） | < 8 s | 0.455 / 0.452 / 0.449 s | ~17× |
| 20 回单窗晚到修订（提交→重扫→定稿→刷新调度） | 每次 < 50 ms | 最大 4.15 ms | ~12× |
| 规模腿峰值内存增量（子进程 `ru_maxrss`−启动基线） | ≤ 74 MiB | 39.4 MiB（绝对峰值 57.8 MiB，基线 18.4 MiB） | ~1.9× |
| 数据规模 | 810,000 条 / 12,500 窗 | `obs=810000，distinct windows=12500，distinct obs_id=810000` | 精确 |

> 性能/内存数字随机器变化，但闸门余量充足；计时只包围“汇总+调度”与
> “单窗修订刷新”，数据装载、12,500 窗首版定稿属于预热，不计入 8 s 闸门。

## 三个历史缺陷的根治方式

1. **跨正北被拆批后报成正南**：旧法对角度做算术平均，`359.5°` 与 `0.5°`
   的算术均值是 `180°`。本系统在**环向矢量空间**合成
   `E=Σw·sinθ，N=Σw·cosθ`，方位 `φ=atan2(E,N)`（正北=0、顺时针为正），
   对称跨零读数在正北汇合（`P1-01`、规模锚点窗 101/102/303）。
2. **整体偏转定角后安稳海区进复测榜**：矢量合成对旋转天然协变——全部角度
   加 δ 后 `(E,N)` 整体旋转 δ，`φ_复原=(φ_旋转−δ) mod 360` 即回原值，
   相干度 ρ 不变；调度的异常判定基于复原后的方向，结论不随零点偏移翻转
   （`P1-03`，含跨正北组转 180° 再反算回正北的对照）。
3. **两股等权反向乱流给出确凿指向**：反向抵消使合矢量 `R≈0`、`ρ≈0`，
   系统判 `UNRELIABLE` 且 `direction=None`（数据库与任务快照均为空），
   调度策略据此走 `STOP_WINDOW/UNRELIABLE`，**绝不虚构主导方向**
   （`P1-05`、`P2-04`）。

## 数学契约（`currentflow/geometry.py`）

方位角约定：度，正北 `0`，顺时针正（东 90 / 南 180 / 西 270）；
任意角先 `% 360` 归一，整周等价角同值。

```
W = Σ w_i            （math.fsum 稳定求和）
E = Σ w_i sin θ_i    （东）
N = Σ w_i cos θ_i    （北）
R = hypot(E, N)
ρ = R / W ∈ [0,1]    （相干度 = 可信强弱；旋转、权重缩放均不变）
φ = degrees(atan2(E, N)) mod 360
```

**可靠界限（公开、单一、可核）**：`RELIABLE_RHO_MIN = 0.02`，
`ρ >= 0.02` 即 `RELIABLE` 并输出 φ；否则 `UNRELIABLE`（φ=None）；
无正权记录为 `NO_DATA`。边界可由两射线权重比直接核算：
`ρ=|a−b|/(a+b)`。验收用三组邻近样本锁死行为（`P1-06`）：

- 权重 100:104 对向 → ρ=4/204=**0.0196078** < 0.02 → 不可靠；
- 权重 100:105 对向 → ρ=5/205=**0.0243902** ≥ 0.02 → 可靠，指向较重一侧；
- 权重 51:49 对向 → ρ 恰为 0.02，按文档化 `>=` 约定归可靠（浮点下
  `fsum`+`hypot` 与阈值常量为同一最近 double，边界行为稳定可复现）。

求和全部使用 `math.fsum`（正确舍入的精确部分和），结果与输入次序、
分批方式无关；独立标尺 `currentflow/ruler.py` 用 Decimal 90 位精度自行
实现 sin/cos/atan2，与生产 `math` 路径完全分离。

**不变量验收**：整周等价（P1-02）、同加/同减偏移反算与 ρ 不变（P1-03）、
权重乘任意正倍数 `k∈{7.3,1e6,1e-9,1e12}` 方向与 ρ 不变（P1-04）、
乱序/重分 5 批/同号重播 40 次/穿插 10 条零权缺测后与标尺吻合且
`total_weight` 等于 `fsum(原权重)`、重播计数精确（P1-07）。

## 架构与模块

```
currentflow/
  geometry.py          纯函数：归一/环距/WindowEval/聚合/可靠界限/调度策略 decide()
  ruler.py             Decimal 90 位独立高精标尺（sin/cos/atan2 泰勒+归约）
  store.py             SQLite 存储：obs 紧凑原始读数、obs_id 主键去重、
                       window_versions 不可变版本+内容指纹、额度台账、任务、决策流水
  schedule.py          Scheduler：单申请 evaluate/sign、整批 run_cycle_bulk、历史翻查
  synth.py             确定性生成器：810,000 条 / 12,500 窗 + 特殊 regime 锚点
  scale_worker.py      第三边规模腿（独立子进程、计时、内存标尺、标尺抽样）
  part1_geometry_checks.py  第一边 14 项检查
  part2_schedule_checks.py  第二边 14 项检查
  acceptance.py        一键演练编排（父进程跑一/二边，子进程跑第三边并汇总闸门）
  drill_common.py      CheckReport / RSS 测量 / 路径
tests/test_core.py     8 个快速 pytest 用例
run_drill.sh           验收入口
pyproject.toml         包元数据与 pytest 配置（零第三方运行时依赖）
```

### 存储与版本模型

- `obs(obs_id PRIMARY KEY, window_id, angle_deg, weight)`：观测号全局唯一；
  覆盖索引 `(window_id, weight, angle_deg)` 支撑全量索引扫描。
- 摄入 `Store.submit_records`：同号同载荷 → `duplicated` 幂等忽略；
  同号异载荷 → `corrected` 原地更正（紧凑、不产生墓碑膨胀）；
  `weight<=0` 计为零权缺测、不参与合成。
- 每次有效摄入对受影响窗 `finalize_window` **完整重扫该窗**，追加
  `window_versions(window_id, version_no, …, direction, coherence, verdict,
  content_hash, created_ts)`，`(window_id,version_no)` 唯一；旧版永不覆盖。
- 任务 `tasks` 以 `idem_key=app_id@version_no` 唯一约束保证
  “同一申请同一版次”只签派一次；`quota_ledger` 每笔签派 −1 且 `ref=task_id`，
  人工核减为 `kind='ADJUST'` 负 delta；剩余额 = `quota_total + Σdelta`。
- `tasks` 行保存当时 `dir_deg/coherence/verdict/offset/常态方向/容差/禁航令/
  签派后剩余额`，即“当时依据”快照；`decisions` 表留每次评估落点流水。

### 调度策略（`geometry.decide` 纯函数，单侧条件可核）

优先级固定：**窗口依据 → 禁航令 → 航次额**。

1. `NO_DATA` / `UNRELIABLE` / 无方向 → `STOP_WINDOW`（不予签派，事由含 ρ）；
2. 可靠但与海区常态方向环向偏差 `≤ anomaly_tol` → `STOP_WINDOW/NORMAL_DOMAIN`；
   （严格 `>` 才算异常，恰在容差内归正常域）
3. 生效禁航令（`active=1 且 now∈[starts,ends]`）→ `WAIT_BAN`（候补，载明令号事由）；
4. 剩余航次额 ≤ 0 → `WAIT_QUOTA`（候补，载明额度用尽/核减）；
5. 全部通过 → `DISPATCHED`，落任务并扣额。

第二边用**同一份 `APP-FLIP`** 完成对照：v1（≈120° 可靠异常）签派得
`TASK-APP-FLIP-V1`；只把该窗读数修订为跨正北正常域（v2，φ≈0.06°）→
同一申请落点翻为 `NORMAL_DOMAIN`；再修订为 4 对 0°/180° 完全抵消（v3）→
翻为 `UNRELIABLE` 且无方向；而 v1 旧任务凭编号与 `(APP-FLIP,1)` 仍可回查
≈120.38° 的当时依据（`P2-01..P2-05`）。额度/禁航的单侧切换、全台并跑、
重复周期幂等与跨海区额度隔离见 `P2-06..P2-14`。

### 两条架构路线的时空代价权衡

任务允许两种架构，本实现选择**路线二（按窗紧凑留存原始读数 + 修订时仅重扫单窗）**：

| 维度 | 路线一：各窗常驻增量矢量和 + 去重索引 | 路线二（本实现）：紧凑原始留存 + 单窗重扫 |
|---|---|---|
| 常驻内存 | 需为 12,500 窗常驻 `(E,N,W)` 累加器与全局去重哈希；810k 去重索引本身可观 | 原始读数在 SQLite（磁盘），进程内只留流式分组的几十项/窗；规模腿峰值增量 **39.4 MiB** |
| 修订延迟 | 理论 O(变更)，但反复增删需补偿/重归一防浮点消去漂移，更正语义复杂 | 单窗 ~65 行 `fsum` 重扫 + 版本写入，实测刷新 ≤ **4.15 ms**（限 50 ms） |
| 求和精度 | 长序列/反复加减有消去漂移风险，需 Kahan/补偿或定期重算 | 每次都从原始值 `fsum` 正确舍入求和，**无漂移**；与乱序/分批无关 |
| 全量汇总 | 读累加器即可（最快），但需保证累加器与原始数据一致 | 覆盖索引流式扫 810k 行，实测整批汇总+调度三遍每遍 **≈0.45 s**（限 8 s） |
| 审计/重演 | 需额外留存变更日志才能重建旧版 | 原始读数 + 不可变版本指纹天然支持任意版次重算与历史翻查 |
| 适用取舍 | 极端高频、窗内记录海量、修订只增不改且内存充足 | 单窗几十~几百条、修订含更正/补传、强调可核与低常驻——与本题预算最贴合 |

结论：本题 810k/12,500（均窗约 65 条）与 20 回高频单窗补传的预算下，
路线二在 8 s / 50 ms / 74 MiB 三条线上都有 2–17 倍余量，且用 `fsum`
从根上消除了增量路线的浮点消去漂移；SQLite 主键索引同时承担去重索引职责。

## 验收演练如何运行（同一次本地演练盯三边）

`python -m currentflow.acceptance`（或 `./run_drill.sh`）：

1. 父进程运行**第一边**（`part1_geometry_checks`，14 项）与**第二边**
   （`part2_schedule_checks`，14 项），输出逐项 `[PASS]/[FAIL]`；
2. 父进程以**独立子进程**运行 `--scale-worker`：铺设 810k/12,500、
   预热（装载+12,500 窗 v1 定稿+首轮调度）、计时三遍汇总调度、
   20 回修订计时、Decimal 抽样标尺、RSS 增量测量，末行输出
   `@@SCALE_JSON@@{...}`；
3. 父进程解析 JSON 并执行**第三边** 6 项闸门，汇总 34 项检查；
   全过打印 `ACCEPTANCE PASS` 并以退出码 0 结束（一/二边失败退出 1，
   规模腿失败退出 2）。

内存测量方法：规模子进程在导入完成后、建库前读 `/proc/self/status`
`VmRSS` 为基线，结束前取 `resource.getrusage(RUSAGE_SELF).ru_maxrss`
（Linux 单位 KiB）高水位，差值即“峰值内存增量”；用独立子进程避免
第一/二边对象污染基线。

## 面向实际使用的 API 片段

```python
from currentflow.store import Store, Record
from currentflow.schedule import Scheduler
from currentflow.geometry import aggregate_pairs

store = Store("drill.db")                 # 或 ":memory:"
store.register_area("SEA-1", "辽东湾", normal_bearing=0.0, anomaly_tol=30.0,
                    quota_total=20, week_id="2026-W50")
store.register_window(1001, "SEA-1")
rep = store.submit_records([Record("OBS-1", 1001, 359.5, 1.0),
                            Record("OBS-2", 1001, 0.5, 1.0)])
print(rep.versions[-1].eval)              # φ≈0°，ρ≈0.99996，RELIABLE

store.register_application("APP-001", "SEA-1", 1001, note="跨零度复测")
sch = Scheduler(store)
result = sch.sign("APP-001")              # 可靠异常+有额度+无禁航 -> 签派扣额
print(result.task_id, result.decision.reason_text)
print(sch.task_basis(result.task_id))     # 当时方向/ρ/政策快照
```

晚到修订只需用同一观测号提交更正（或新观测号补传）：`submit_records`
自动去重/更正、重扫单窗、追加 v2；`sch.evaluate("APP-001")` 立即读到
最新定稿落点，`store.list_versions(1001)` 与 `sch.task_basis_by_app_version`
保留全部旧版依据。
