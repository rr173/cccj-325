# 业余路跑赛中核验后端

Python + FastAPI + SQLite。比赛使用本地整数秒与号码牌，只做赛中核验，
**不计算排名、不设奖项**。

## 运行

```bash
pip install -r requirements.txt
uvicorn race_verify.main:app            # 默认数据库 /workspace/race_verify.db
RACE_VERIFY_DB=/path/to/race.db uvicorn race_verify.main:app
# 交互式文档：http://127.0.0.1:8000/docs
pytest -q                               # 27 个测试（纯逻辑 + API 集成）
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

## 数据模型（SQLite）

| 表 | 说明 |
| --- | --- |
| `courses` | 赛道 |
| `timing_points` | 赛道有序计时点（站点可重复，position 唯一） |
| `route_switch_configs` | 每赛道至多一条；`activated_at` 非空即锁定 |
| `runners` | 号码牌 → 出发赛道、出发时刻 |
| `scans` | 实测扫描，`scan_code` 唯一保证幂等 |
| `departures` | 离场登记、不可变凭据快照、复核状态 |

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

## 代码结构

```
race_verify/
  verification.py   # 纯函数：贪心匹配 + 路线判定，无 IO 依赖
  database.py       # SQLite 连接、WAL、建表、事务
  models.py         # Pydantic 模型
  services.py       # 事务编排、幂等、复核标记
  main.py           # FastAPI 路由与应用工厂
tests/
  test_verification.py   # 规则级单测
  test_api.py            # 端到端集成测试（每测独立临时库）
```
