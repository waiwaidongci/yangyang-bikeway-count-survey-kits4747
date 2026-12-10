# 换标批次逐盒查验方案与盘点修复说明

> 适用任务：同一新盒号跑两趟被报成两台陌生盒；换标单含多套新旧号对照与可能性，
> 开盒才能读到旧号；在每档开盒上限下求最小平均开盒数并选档指导查验；
> 晚到开盒记录入账后借盒扣下校准仍可能过期的盒；四人并发查盘点 p95 ≤ 110ms。

本方案对应代码：`service/domain/relabel.py`（精确求解）、
`service/domain/openings.py`（开盒记录台账与扣下判定）、
`service/domain/counter_kits.py`（按盒聚合陌生盒、校准扣下规则）、
`service/domain/diagnostics.py`（盘点数与跨趟去重、`inventory-count`）、
`service/application.py`（只读快速路径）、`service/http_api.py`（盘点 GET 路由）。
数据：`fixtures/relabel-sheet.json`（本批换标单）、
`fixtures/relabel-demo.json`（18 步端到端回放）。

## 1. 换标单与问题模型

`fixtures/relabel-sheet.json` 记录本批 **7 只盒**的新号 `XH-01..XH-07`、
旧号 `JH-A..JH-G`，以及换标时估计的 **5 套完整新旧号对照**（候选世界）及概率：

| 对照套 | id | 可能性 | 与顺号表的差异 |
| --- | --- | --- | --- |
| 对照一 | `map-base` | 0.55 | 无（新号顺序对应旧号顺序） |
| 对照二 | `map-cycle-cde` | 0.15 | XH-03/04/05 的 JH-C/D/E 循环错贴 |
| 对照三 | `map-three-swaps` | 0.10 | 01-02、03-04、06-07 三对互换 |
| 对照四 | `map-two-swaps` | 0.12 | 仅 03-04、06-07 两对互换 |
| 对照五 | `map-swap-cycle` | 0.08 | 03-04 互换，且 05-06-07 循环错贴 |

概率和为 1。开盒 `XH-i` 会读到该盒真实旧号；在某个候选对照下，这相当于一次
确定性观测，排除所有在该新号上给出不同旧号的对照套。目标是**认清整批**：
把候选收敛到唯一对照套（于是 7 只盒的新旧号全部确定）。

策略是一棵自适应决策树：每一步选择一只未开的盒，按读到的旧号走不同分支。
- **平均开盒数**：按换标单概率对所有叶子路径长度求期望（库管口径，平时少开盒）。
- **开盒上限 K**：策略在任何概率分支上都不得超过 K 盒（夜班交班时限口径）。
- 对每个 K，用记忆化动态规划求**约束下的最小期望开盒数**；概率用
  `fractions.Fraction` 精确计算，结果同时给出分数与小数。

求解器是通用的：动作 `plan-relabel-inspection` 的输入接受任意换标单
（`candidate_maps` 中每套含 `id/probability/mapping`，支持 `plans/mappings`
等别名与 `[新,旧]` 对写法），并返回每档表、推荐档、完整策略树和逐盒查验卡。

## 2. 每档开盒上限下的最小平均开盒数

对 `fixtures/relabel-sheet.json` 的精确计算结果（`python3 scripts/relabel_report.py`
可重新生成）：

| 开盒上限 K | 该上限内能否保证认清整批 | 最小平均开盒数 | 精确值 | 该最优策略最坏开盒数 |
| --- | --- | --- | --- | --- |
| 1 | 否（没有任何一只盒能一次区分全部 5 套对照） | — | — | — |
| 2 | 是 | **1.9200** | 48/25 | 2 |
| **3（推荐档）** | 是 | **1.5000** | 3/2 | 3 |
| 4 | 是 | 1.5000 | 3/2 | 3 |
| 5 | 是 | 1.5000 | 3/2 | 3 |
| 6 | 是 | 1.5000 | 3/2 | 3 |
| 7 | 是 | 1.5000 | 3/2 | 3 |

- 保证认清整批的**最少最坏开盒数是 2**（存在一棵深度 2 的决策树）。
- 但 K=2 的最优策略为了在两条分支上都压到 2 盒，必须先开“均衡判别盒”
  `XH-06`，只有 8% 的批次（对照五）能在 1 盒内确认，其余 92% 都要开 2 盒，
  平均 **1.92**。
- 放宽到 **K=3** 后，最优策略先开信息增益与高概率收益最大的 `XH-04`，
  70% 的批次（对照一 0.55 + 对照二 0.15）开 1 盒即确认，10% 开 2 盒，
  20% 开 3 盒，期望恰为 `0.70×1 + 0.10×2 + 0.20×3 = 1.5`，
  且这已经等于**无上限全局最优**；K≥3 不再改善平均值。

## 3. 选档与逐盒查验指导

**选 K=3 档**（换标单 `selected_cap: 3`，求解器推荐规则：从最小可行档起，
第一个平均成本距无上限最优 ≤0.10 盒的档位）。它同时满足两个岗位的诉求：

- 库管（平时少开盒）：平均只开 **1.5 盒/批**，比最紧的 K=2 档少开
  `1.92−1.50 = 0.42` 盒/批（降幅约 22%），并达到全局最优；
- 夜班（最迟赶上交班）：**任何分支最迟开 3 盒**即可认清整批，
  可把“3 只盒 × 单盒开验时长”写入交班时限；20% 的批次会用到第 3 盒，
  提前在排班中预留这一档余量即可。

### 逐盒查验决策树（K=3 最优策略）

1. **第 1 步：开 `XH-04`**，记录读到的旧号：
   - 读到 `JH-D`（概率 55%）→ 直接确认 **对照一 `map-base`**，整批映射确定，结束（只开 1 盒）。
   - 读到 `JH-E`（概率 15%）→ 直接确认 **对照二 `map-cycle-cde`**，结束（只开 1 盒）。
   - 读到 `JH-C`（概率 30%）→ 剩余对照三/四/五，进入第 2 步。
2. **第 2 步：开 `XH-01`**（在 `JH-C` 分支内的条件概率：`JH-A` 占 2/3、`JH-B` 占 1/3）：
   - 读到 `JH-B`（该分支条件概率 33.3%，联合概率 10%）→ 确认 **对照三 `map-three-swaps`**，结束（共开 2 盒）。
   - 读到 `JH-A`（条件概率 66.7%，联合概率 20%）→ 只剩对照四/五，进入第 3 步。
3. **第 3 步：开 `XH-05`**：
   - 读到 `JH-E`（条件概率 60%）→ 确认 **对照四 `map-two-swaps`**（共开 3 盒）。
   - 读到 `JH-G`（条件概率 40%）→ 确认 **对照五 `map-swap-cycle`**（共开 3 盒）。

确认任一对照套后，动作返回的 `old_mapping` 即给出 7 只新号到旧号的完整对照，
可直接用于更正盘点台账。查验时每开一盒都应提交一条 `record-box-openings`
记录（含 `record_id/box/opened_at`，读到的 `old_label`，以及现场看到的
校准状态 `calibration.state`），它同时是下一节借盒扣下的依据。

### 代价说明（为什么不是 K=2 或 K=7）

- **选 K=2 的代价**：时限最硬（最多 2 盒），但平均 1.92 盒，且策略固定先开
  `XH-06`，无法利用 55% 高概率顺号表的“一盒确认”捷径；按每批 7 盒的换标规模
  折算，长期比 K=3 多开约 28% 的盒次（`1.92/1.5−1`）。
- **选 K=3 的代价**：尾部分支（联合概率 20%）要开到第 3 盒，最坏占用时间比
  K=2 多一只盒的开验时长；但平均成本更低且已达无上限最优，K=4..7 不会再减少
  平均开盒数，只会放松交班约束、增加不可控的最坏等待，故不选更大档。
- **选 K=1**：数学上不可行——存在正概率分支无法在一盒内区分，强行只开一盒会
  留下多套对照，无法“整批认清”。

复现：

```sh
python3 scripts/relabel_report.py                      # 打印本单中文方案
python3 -m service plan-relabel-inspection --input fixtures/relabel-sheet.json
python3 -m service --db state/relabel-demo.sqlite3 demo --scenario fixtures/relabel-demo.json
```

## 4. 修复现有诊断接口的盘点数

根因：`counter_kits.analyze` 对目录中不存在的盒发出 `unknown_box` 异常时，
把**测量事件 id**（每趟/每条记录不同）当作异常主体 `subject`。于是同一新盒号
`XH-NEW-9` 跑两趟（两个事件、两个流）会生成两条不同主体的异常，
`diagnose-incidents` 的 `incident_count` 与 `list-inventory-incidents` 的
`total_open_incidents` 都把它计成两台陌生盒。

修复（保持既有事件/闭单机制与全部旧契约）：

1. `analyze` 对未知盒按**盒号聚合**：一个未知盒在同一帧内的多次出现合并为
   一条 `unknown_box`，`subject=盒号`，`residual=出现次数`，
   `evidence.sightings` 保留每次事件/频道/站点/时段证据。
2. 每份诊断报告新增 `inventory_count`（`observations.tally_boxes`）：
   `catalog_box_count / observed_box_count / known_observed_box_count /
   unknown_box_count / unknown_boxes / boxes`，盘点数按物理盒去重。
3. `list-inventory-incidents` 跨最新帧（跨趟/跨流）按 `(rule, subject)`
   去重：`total_open_incidents` 改为全局去重数（同一新盒两趟 = 1），
   原逐流相加值保留为 `per_stream_open_incident_sum`，并新增
   `distinct_open_incidents` 与跨趟汇总的 `unknown_box_count/unknown_boxes`
   （含 `streams` 与各趟证据）。
4. 新增只读动作 `inventory-count`（HTTP `GET /v1/inventory-count`）：
   一条 SQL 取各流最新帧与诊断报告，合并出全批次盘点：目录盒数、趟数、
   去重观测盒数、已知/陌生盒数、每盒 `sightings/trips/channels/events`、
   未闭异常的按规则计数。

回归断言见 `tests/test_inventory_count.py`：两趟同一新盒在单帧诊断、
跨流滚动汇总、全量盘点三个层面都只计 1；同一帧两跑合并 residual=2；
四人 80 次并发盘点结果一致。原有 72 个测试与 13 步 `demo.json` 全部不变通过。

## 5. 晚到开盒记录入账后的借盒扣下规则

新增台账表 `box_opening_records`（`service/domain/openings.py`），
动作 `record-box-openings` 逐笔入账，字段：

- `record_id`（幂等键：同 id 同内容重放返回 `replayed:true`；同 id 不同内容 409）；
- `box`（当前新盒号）、`opened_at`（实际开盒时间）、`arrived_at`（入账时间，
  允许晚于开盒，默认等于 `opened_at`；`arrived_at < opened_at` 拒绝）；
- `old_label`（开盒读到的旧号，可空）；
- `calibration.state`：`valid`（必须带 `calibrated_until`）/ `expired` /
  `unknown`（未记录或校准贴不可辨认）；
- `note`。

借盒候选的校准判定集中在 `counter_kits.calibration_allows(box, station_end, opening)`：

1. 目录基线：站点窗口结束时刻 `end_at > box.tested_until` →
   `catalog_calibration_expired`（原有硬规则，半开边界与“按结束时刻判定”不变）；
2. 无开盒记录：只按目录判定（“其余照借”）；
3. 最新一笔已入账开盒记录为 `expired` →
   `opening_record_reports_expired`，扣下；
4. 状态为 `unknown`/缺失校准信息 → `calibration_unverified_after_opening`，
   即“仍可能校准过期”，扣下；
5. 状态为 `valid`：以 `calibrated_until`（缺省回退目录 `tested_until`）
   覆盖站点窗口结束时刻，不足则 `opening_calibration_window_too_short`，扣下；
6. 扣下的盒不进入该站点候选，其余盒照常按电量/固件/枢纽/频道/重叠规则排序分配。

集成点：

- `recall-bikeway-count-kits` 生成建议时读取台账最新记录，响应新增
  `calibration_holds`（`box/station/reason/record_id/calibration_state`）；
  若扣下后无可用候选，`status` 为 `no_match`（有未闭不变量时仍是
  `invariant_hold`，优先级不变）。
- 新增 `preview-calibration-holds`：用与借取相同的站点条件预检扣下名单。
- `release-survey-kit` 签发前调用 `openings.guard_release` 对候选盒按**当前**
  台账复核：建议生成后才到的晚到记录若把所选盒置为校准风险，返回
  `409 calibration_hold`，拒绝签发；补传 `valid` 记录后同一回执可正常签发。
  台账只增不改，最新一笔（按入账 rowid）代表当前证据，因此“先扣下、
  后补复检合格”的流程可闭环。

端到端回放见 `fixtures/relabel-demo.json` 第 9–18 步：无记录时优先选
电量最高的 `XH-01`；三笔晚到记录（unknown/expired/valid）入账后，
预检与新建议只保留 `XH-03` 并列出 `XH-01/XH-02` 扣下原因；旧建议
`plan-before` 签 `XH-01` 被 409 拦截；补传 `XH-01` 复检合格记录后
回执 `R1` 签发成功，`inspect-release` 为 `ready`。

## 6. 四人并发查盘点的性能

- HTTP 层本就是 `ThreadingHTTPServer`（守护线程、backlog 32），SQLite 为
  WAL、外键开启、`synchronous=NORMAL`；每个请求独立连接。
- `Application` 新增**只读快速路径**：`READ_ACTIONS` 中的查询/诊断/规划动作
  使用延迟 `BEGIN` 快照事务，不申请 `BEGIN IMMEDIATE` 写锁、不写审计/回执，
  因而四个盘点读者互不串行，也不与业务写事务互斥；错误翻译与 422/404/503
  契约保持不变。写动作（暂存、发布、实测、建议、签发、开盒记录）仍走
  原“写事务 + 审计 + 可选回执”路径。
- 新增 `GET /v1/inventory-count?limit=&inventory_version=` 只读路由
  （参数校验返回 `400 invalid_inventory_query`），POST 动作
  `inventory-count` 同样走只读快速路径。

实测（本机 Linux/aarch64，10 核；脚本 `scripts/check_concurrency.py`，
4 线程屏障齐发，每线程 40 次，共 160 次）：

| 负载 | p50 | p95 | max | 结论 |
| --- | --- | --- | --- | --- |
| 重压：800 目录盒、60 趟最新帧（每帧 20+ 行，响应含全量盒明细），POST `inventory-count` | 37.6 ms | **57.4 ms** | 67.5 ms | ≤110ms PASS |
| 同上，GET `/v1/inventory-count` | 33.0 ms | **56.1 ms** | 69.9 ms | PASS |
| 同上，POST `list-inventory-incidents` | 13.6 ms | **21.8 ms** | 33.5 ms | PASS |
| 真实 `python3 -m service serve` + 换标场景库（3 盒/3 趟），4×50 GET 盘点 | 1.9 ms | **3.6 ms** | 6.8 ms | 余量极大 |
| 同一真实服务，4×50 POST `list-inventory-incidents` | — | **3.6 ms** | 13.9 ms | PASS |

复现：

```sh
python3 scripts/check_concurrency.py                 # 默认 800 盒/60 趟/每线程 25 次
python3 scripts/check_concurrency.py --requests 40  # 更稳的样本量
```

脚本在 p95 > 110ms 时以非零码退出，可直接作为验收命令。

## 7. 测试与运行

```sh
python3 -m unittest                 # 95 个测试全部通过（原 72 + 新增 23）
python3 -m service demo             # 原 13 步业务演示，断言不变
python3 -m service demo --scenario fixtures/relabel-demo.json \
    --db state/relabel-demo.sqlite3 # 新 18 步端到端场景
python3 -m service actions | grep -E 'relabel|opening|inventory-count'
```

新增测试：`tests/test_relabel.py`（DP 精确值、叶子分布、单调性、校验、
文档渲染）、`tests/test_inventory_count.py`（跨趟/帧内去重、并发一致、
404）、`tests/test_openings.py`（校准判定、台账幂等/冲突、扣下与签发守卫）、
`tests/test_relabel_scenario.py`（场景进程内 + CLI 回放、HTTP 路由）。

容器方式不变：`docker compose up -d --build --wait` 后
`docker compose exec api python3 -m service demo --scenario fixtures/relabel-demo.json`
（compose 把 `/app` 作为 WORKDIR，fixtures 随镜像 COPY；状态在命名卷 `/data`）。
