# 业余路跑赛中核验后端

Python + FastAPI + SQLite。比赛使用本地整数秒与号码牌，只做赛中核验，
**不计算排名、不设奖项**。内置退赛选手接驳调度：班次、订座、站点办结、
取消/折返与自动重排。

## 运行

```bash
pip install -r requirements.txt
uvicorn race_verify.main:app            # 默认数据库 /workspace/race_verify.db
RACE_VERIFY_DB=/path/to/race.db uvicorn race_verify.main:app
# 交互式文档：http://127.0.0.1:8000/docs
pytest -q                               # 93 个测试（纯逻辑 + API 集成）
```

## 领域模型与规则实现

### 1. 有序计时点与严格递增匹配

赛道是计时点的有序序列（`timing_points.position` 从 1 连续编号）。
判定某选手完成到第几个点，等价于在其全部扫描记录中为点序找最长可合法
完成的前缀（`verification.longest_prefix_match`）：

- 按位置顺序贪心选取「站点相符、时刻**严格大于**上一已选时刻、且未被
  使用」的最早一次扫描；
- 取最早可行扫描不会损害后续位置（替换成更早的扫描只会让约束更松），
  因此贪心保证最长前缀，同时每个 `scan_id` 至多满足一个位置；
- 乱序、迟报数据与实时数据走同一条路径——新扫描入库后整体重算，旧点
  自然能补足原有缺口；
- 同一站点编号允许在一条赛道的不同位置重复出现，但必须由不同的扫描
  分别满足。

### 2. 扫描上报的幂等性

`scans.scan_code` 唯一。同一扫描编号原样重送返回 `200 + created=false`，
不改变任何判定；同编号但 `bib/station/ts` 不一致返回 `409`。批量接口
`/scans/batch` 中任一号码牌不存在则整批回滚。

### 3. 备用路线（全场只切换一次）

- 配置（`PUT /courses/{id}/switch`）：给出原赛道、备用赛道与切换点在
  原赛道中的位置 `switch_position`。系统校验两条赛道前
  `switch_position` 个点逐一相同（共用前缀），切换点重复出现时由该
  位置字段消歧。
- 启用（`POST .../switch/activate`，携带本地整数秒启用时刻）后配置锁定，
  不可重复启用或修改。
- 选手路线判定（`build_determination`）：
  1. 先在原路线上匹配，得到「合法走完共用前缀的**最早**切换时刻」；
  2. 该时刻**严格早于**启用时刻（或尚未启用、前缀未走通）→ 仍走原路线；
  3. 否则（时刻 `>=` 启用时刻）→ 在备用赛道完整点序上重跑匹配，共用
     前缀结果不变，后缀使用尚未占用的扫描；
  4. 扫描同时支持两种路线时，只以最早切换时刻定线，**不因备用后缀缺点
     而改挑更晚的切换**。

### 4. 终点离场与迟报复核

- `POST /departures`：仅当当前判定 `completed=true` 才放行；登记时把
  完整判定写入不可变凭据快照 `credential_snapshot`。已登记离场不能
  撤销、不能重复登记（`409`）。
- 每次新扫描入库或切换启用后，对该选手（或该赛道全部已出发选手）重算
  判定并刷新离场标记：
  - 未离场：直接使用新判定，不做任何标记；
  - 已离场且当前判定仍可验证：维持已验证；
  - 已离场但当前路线下无法再验证：置 `needs_review=true` 并记录原因，
    **原凭据快照原样保留**。
- 复核（`POST /departures/{bib}/review`）严格按当前判定处理：仍缺点时
  返回 `409`，不能报已验证；当前可完整验证时才清除标记并记录
  `reviewed_at`。待复核标记不会因迟报自动消除，必须人工处理。

### 5. 接驳调度（退赛选手接驳车）

退赛选手按已登记号码牌办理接驳；赛中计时扫描与终点离场记录照常使用，
互不影响。

**班次**：调度员录入有序停靠点（`position` 从 1 连续编号，同名站由位置
区分）、各站计划时间（严格递增的整数秒）与载客量。

**接驳请求**：号码牌、候车站、最早可上车时间、目的站；同一选手至多有
一单未完成（`pending`/`booked`），到达目的站并实际下车后结单
（`completed`）。

**订座**：受理请求时尝试一次订妥整段行程——

- 直达或换乘一次；换乘须同站，且前车计划到达**早于**后车计划发车；
- 各段上车站须未办结，且计划时间不早于当前时间与请求时间下限；
- 载客量按相邻停靠点区间分别计算，已预约与已上车的人都占座，区间座位
  空出后可供后续区间使用；
- 排序：优先最早到达，其次少换乘，再按班次编号与停靠位置；
- 没有可订行程就登记 `pending`（待安排），调度员可用
  `POST /shuttles/requests/{id}/rearrange` 重新安排。

**站点办结**：按停靠顺序逐站办结，办结时间不得早于该站计划时间；提交
实际下车与上车号码牌列表，同一站先下后上。

- 到约定下车位置（折返时为新终点）的在车乘客须逐一登记下车才能办结；
- 上车须持该段预约；换乘者须已确认从前车下车；
- 办结后未上车的预约失效；
- 名单校验失败（无预约上车、应下未下、重复号码等）整条命令拒绝，
  不留下部分记录。

**取消与折返**：班次可在首站办结前取消；也可指定一个仍未办结的停靠位
置作为新终点（可多次提前），后续各站不再停靠。原计划在截掉部分下车的
在车乘客改在新终点下车，仍须现场确认。

**自动重排**：班次取消、站点办结使预约失效、或折返改变在车乘客下车位
置时，释放受影响者**所有**尚未上车的车段，并按接驳请求的受理顺序重排：

- 还在车上的人：从必须下车的位置（约定下车位置与新终点取早）及其计划
  时间起接续；
- 已下车的人：从最后一次实际下车处起接续；
- 其余人：从原候车站起接续；
- 重排仍遵守原请求时间下限、当前时间与换乘时间条件；找不到行程则回到
  `pending`，等待调度员重新安排。

**命令幂等与顺序**：所有调度变更命令（录班次、请求、办结、取消、折返、
重新安排）都携带操作编号 `op_id` 与当前赛事时间 `now`——

- 同一 `op_id` 且内容一致的重送取回首次处理结果（状态码与响应体原样
  返回），不产生重复记录；
- 同一 `op_id` 内容不同返回 `409`；
- `now` 按非递减顺序办理，早于上一命令即拒绝；处理失败的命令不占用
  操作编号，修正后可重办；
- 每条命令在单个事务内完成「幂等检查 → 时间检查 → 业务处理 → 记录
  结果」，并有进程级串行化：并发的订座、办结与折返总能按某一个合法的
  办理顺序解释，失败整体回滚，不留部分预约、释放或乘车记录。

**查询**：

- `GET /shuttles/requests/{id}`：当前预约（各段班次、上下车位置与计划
  时间、状态）、已发生的上下车、是否还需安排（`needs_arrangement`）；
- `GET /shuttles/trips/{id}`：各停靠点状态与实际办结情况（办结时间、
  实际上下车名单）、尚未走过的各段占座。

### 6. 补给调拨（入库、预留、发运、点收、召回）

比赛当天补给站之间调拨饮水与食品，同一站也在向选手发放。补给写操作与
接驳命令各自维护独立的命令流（互不推进对方的时间游标），但语义一致：
都携带 `op_id` 与 `now`，同号同参重送取回原结果、同号异参 `409`，
`now` 按非递减顺序办理，失败整体回滚、不占用操作编号；查询以最近一次
**成功**补给操作的时间（`as_of`）为准。

**批号台账**：站务按补给站、品种、批号、到期时刻与正整数数量登记入库，
时间一律是赛事本地整数秒。同一品种的同一批号跨站共用到期时刻与召回
状态（重复登记须给出相同到期时刻，否则 `409`）。召回是全局且不可撤销
的。批号在任一时刻只有两种状态：合格（未召回且到期时刻**严格晚于**
当前时间）或隔离。召回或到期的货仍须记账（入隔离库存），但不得发放或
发运；到期不需要命令，查询时间越过到期时刻后自动归入隔离，账目不搬移。

**调拨受理与预留**：一张调拨单给出来源站、目的站、品种、所需数量与
目的站要求的保质下限 `min_expiry`；合格批次的到期时刻必须同时严格晚于
当前时间与该下限。库存不够也受理（单据先建起来，缺口可后续补足）。

- 每单**尚需落实量** `outstanding` = 所需数量 − 已按合格货确认的实收量
  − 当前仍合格的在途量（不为负）；
- 来源站的合格库存按调拨单**受理顺序**（单号升序）尽量预留，可只预留
  一部分；后单只能用前单落实后剩下的库存，因此不可能挤掉前单可得到的
  数量。预留只是数量口径，**不指定批号**；
- 预留不持久化为批号绑定：每次查询与每次写操作都按最新库存/有效性
  **整体重算**（`_allocation_plan`）。重算时每单在满足下限的批次里按
  FEFO 取用——先到期先出、同到期按批号字典序。早单先吃最短保质期的
  批次，因此两张单都能保住的量不会只因早单曾「占过」某批次而少算；
- 召回/到期使在途量不再算作可用到货后，`outstanding` 自动回升，新预留
  与后续操作立即使用新分配；此前已按合格货确认的履约量不倒扣。

**发运与站内发放**：

- 发运指定调拨单与不超过其当前预留的数量，由服务按该单的 FEFO 分配
  选批（一次可拆成多个实际批号的在途批）。发运后货物立即离开来源站、
  减扣来源站账目，形成带实际批号与数量的在途批；
- 站内直接发放按品种与数量办理，同样 FEFO 选批，但只能动用**扣除全部
  调拨预留后的自由合格库存**，不能占用任何调拨单的预留；合格库存不足
  （含只剩隔离货）时整单拒绝。

**点收与结清**：目的站按发运批次与实际批号分次点收，实收不得超过该
在途批余量（可携带 `lot_no` 核对）。点收时刻合格则计为合格履约，召回
或到期的货照实入目的站**隔离库存**，不计合格履约；点收后再召回/到期
不改变已确认的合格履约量，但该批在各站尚存的货仍统一隔离。在途货召回
或到期后不再算可用到货，但不抹掉仍须点收的货。结清（`settle`）要求
全部在途批点收完毕，未收到的余量记为 `shortage`（短缺，不退回来源
站），结清后不能再发运或点收。

**并发与持久化**：所有补给写操作在单个 `BEGIN IMMEDIATE` 事务内完成
「幂等检查 → 时间检查 → 业务处理 → 记录结果」，并持有进程级锁；
发放、发运、点收与召回并发时，库存与履约结果总能由某一个合法办理顺序
解释，失败不留部分变化；记录全部落 SQLite，重启不丢，重启后重送同一
操作编号仍取回原结果。

## 数据模型（SQLite）

| 表 | 说明 |
| --- | --- |
| `courses` | 赛道 |
| `timing_points` | 赛道有序计时点（站点可重复，position 唯一） |
| `route_switch_configs` | 每赛道至多一条；`activated_at` 非空即锁定 |
| `runners` | 号码牌 → 出发赛道、出发时刻 |
| `scans` | 实测扫描，`scan_code` 唯一保证幂等 |
| `departures` | 离场登记、不可变凭据快照、复核状态 |
| `shuttle_trips` | 接驳班次（载客量、active/truncated/cancelled、新终点） |
| `shuttle_stops` | 班次有序停靠点（position 区分同名站，计划时间、办结状态） |
| `shuttle_requests` | 接驳请求（号码牌、候车站、目的站、时间下限、状态） |
| `shuttle_bookings` | 一次安排订妥的整段行程（initial/rebook） |
| `shuttle_legs` | 行程车段：预约 → 上车 → 下车，或失效释放 |
| `shuttle_operations` | 调度命令幂等：操作编号 → 原处理结果 |
| `shuttle_meta` | 命令流元数据（上一命令的赛事时间） |
| `supply_stations` | 补给站登记 |
| `supply_lots` | 批号台账：品种+批号唯一，跨站共用到期时刻与召回状态 |
| `supply_stock` | 各站各批账目单量；合格/隔离由批号状态与查询时间派生 |
| `supply_transfers` | 调拨单（来源/目的站、品种、数量、保质下限、短缺与结清状态） |
| `supply_shipments` | 发运形成的在途批（实际批号、数量、已点收量） |
| `supply_receipts` | 点收流水（分次点收，记录点收时刻合格判定） |
| `supply_issues` | 站内直接发放流水 |
| `supply_operations` | 补给写操作幂等：操作编号 → 原处理结果 |
| `supply_meta` | 补给命令流元数据（上一成功操作的赛事时间） |

## API 一览

| 方法/路径 | 作用 |
| --- | --- |
| `POST /courses` / `GET /courses` | 建赛道 / 列表 |
| `PUT /courses/{id}/switch` | 配置备用路线（启用前可改） |
| `GET /courses/{id}/switch` | 查配置 |
| `POST /courses/{id}/switch/activate` | 指定时刻启用（一次性，锁定） |
| `POST /runners` | 选手出发并分配赛道 |
| `GET /runners/{bib}/status` | 当前路线判定与离场状态（不含排名） |
| `POST /scans` | 单条扫描上报（重送 200/新记录 201/冲突 409） |
| `POST /scans/batch` | 批量上报（原子事务） |
| `POST /departures` | 终点按核验许可登记离场 |
| `GET /departures/{bib}` | 查离场凭据与复核状态 |
| `POST /departures/{bib}/review` | 赛务复核（缺点则拒绝） |
| `POST /shuttles/trips` | 录入班次（停靠点、计划时间、载客量） |
| `GET /shuttles/trips` / `GET /shuttles/trips/{id}` | 班次列表 / 各段占座与办结情况 |
| `POST /shuttles/trips/{id}/cancel` | 首站办结前取消班次（自动重排） |
| `POST /shuttles/trips/{id}/truncate` | 指定未办结位置为新终点（自动重排） |
| `POST /shuttles/trips/{id}/stops/{pos}/complete` | 办结一站（先下后上，未上车预约失效） |
| `POST /shuttles/requests` | 受理接驳请求并尝试订妥整段行程 |
| `GET /shuttles/requests` / `GET /shuttles/requests/{id}` | 请求列表（可按号码牌过滤）/ 单查询 |
| `POST /shuttles/requests/{id}/rearrange` | 调度员为待安排的单重新安排 |
| `POST /supply/stations` / `GET /supply/stations` | 登记补给站 / 列表 |
| `POST /supply/inbound` | 入库（站、品种、批号、到期时刻、数量；到期货入隔离） |
| `GET /supply/lots?variety=` | 批号台账：到期时刻、召回状态、当前是否合格 |
| `GET /supply/stations/{station}` | 按站查看各批可用与隔离库存、品种合计 |
| `POST /supply/transfers` | 受理调拨单（不够也受理，返回预留与缺口） |
| `GET /supply/transfers?status=` / `GET /supply/transfers/{id}` | 调拨单列表 / 单详情 |
| `POST /supply/transfers/{id}/ship` | 按不超过预留的数量发运，服务 FEFO 选批 |
| `POST /supply/shipments/{id}/receive` | 目的站分次点收（可核对批号） |
| `POST /supply/transfers/{id}/settle` | 结清，未收到余量记短缺 |
| `POST /supply/issues` | 站内直接发放（不占用调拨预留） |
| `POST /supply/recalls` | 全局召回批号（不可撤销） |

所有 `POST /shuttles/**` 命令都携带 `op_id`（操作编号，幂等）与 `now`
（当前赛事时间，非递减）。所有 `POST /supply/**` 写操作同样携带
`op_id` 与 `now`，两套命令流的时间游标与幂等表相互独立。

### 补给接口使用示例

```bash
# 1. 登记两个补给站
curl -X POST localhost:8000/supply/stations -H 'content-type: application/json' \
  -d '{"op_id":"s1","now":1000,"station":"A"}'
curl -X POST localhost:8000/supply/stations -H 'content-type: application/json' \
  -d '{"op_id":"s2","now":1000,"station":"B"}'

# 2. A 站入库 10 件水（批号 W1，到期时刻 5000）
curl -X POST localhost:8000/supply/inbound -H 'content-type: application/json' \
  -d '{"op_id":"i1","now":1000,"station":"A","variety":"water",
       "lot_no":"W1","expiry_at":5000,"quantity":10}'

# 3. 开调拨单：A → B，6 件水，目的站要求到期时刻晚于 3000
curl -X POST localhost:8000/supply/transfers -H 'content-type: application/json' \
  -d '{"op_id":"t1","now":1000,"source":"A","destination":"B",
       "variety":"water","quantity":6,"min_expiry":3000}'
# 响应含 reserved（预留）、outstanding（尚需落实）、gap_after_reservation

# 4. 分批发运（数量不得超过预留；批号由服务 FEFO 选定）
curl -X POST localhost:8000/supply/transfers/1/ship \
  -H 'content-type: application/json' -d '{"op_id":"sh1","now":1100,"quantity":4}'

# 5. B 站按在途批分次点收
curl -X POST localhost:8000/supply/shipments/1/receive \
  -H 'content-type: application/json' \
  -d '{"op_id":"r1","now":1200,"shipment_id":1,"quantity":4}'

# 6. 全部点收后结清，未收到余量记 shortage
curl -X POST localhost:8000/supply/transfers/1/settle \
  -H 'content-type: application/json' -d '{"op_id":"se1","now":1300}'

# 查询：站内各批可用/隔离库存；调拨单履约口径与各批实收、短缺
curl localhost:8000/supply/stations/A
curl localhost:8000/supply/transfers/1
```

## 代码结构

```
race_verify/
  verification.py   # 纯函数：贪心匹配 + 路线判定，无 IO 依赖
  database.py       # SQLite 连接、WAL、建表、事务
  models.py         # Pydantic 模型
  services.py       # 核验事务编排、幂等、复核标记
  shuttle.py        # 接驳调度：班次/订座/办结/折返/重排、命令幂等与串行化
  supply.py         # 补给调拨：入库/预留重算/FEFO 发运/点收/召回、命令幂等与串行化
  main.py           # FastAPI 路由与应用工厂
tests/
  test_verification.py   # 规则级单测
  test_api.py            # 核验端到端集成测试（每测独立临时库）
  test_shuttle.py        # 接驳调度端到端测试（每测独立临时库）
  test_supply.py         # 补给调拨端到端测试（每测独立临时库）
```
