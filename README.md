# 多站巡测变暗机会 API（FastAPI + SQLite + Docker Compose）

同一颗星被多个台站巡测时，要估算短暂变暗的发生率，首先要确定：**在分析员指定的起点范围内，哪些整数毫秒时刻开始的、指定时长的变暗，能被至少 K 个不同台站各自无缝完整记录**。本服务按「场次 × 台站」报送有效曝光时段，合并同站相接/重叠曝光，用事件扫描（不逐毫秒试算）返回合格起点的连续整数区间与总毫秒数；支持整份更正本站曝光、版本固定复查，以及 Docker Compose 一键启动。

- 框架：FastAPI 0.165 + Pydantic v2 + Uvicorn
- 存储：SQLite（WAL，标准库 `sqlite3`，无 ORM 依赖）
- 所有时刻/时长均为**整数毫秒**

---

## 1. 语义约定（实现与测试均以此为准）

1. **曝光区间与变暗区间都是半开区间 `[start_ms, end_ms)`：含首不含尾。**
   曝光可用 `start_ms + duration_ms` 或直接给 `end_ms` 表示。
2. **分析员指定的起点范围是闭区间 `[start_from_ms, start_to_ms]`**，两端的整数毫秒都是候选起点。
3. 一次变暗为 `[x, x + duration_ms)`，`duration_ms > 0`。它可以结束在查询起点范围之外——查询范围只约束起点 `x`，不截断变暗末端。
4. 对同一台站，**相接（`[a,b)` 与 `[b,c)`）或重叠的曝光合并为一条无缝覆盖段**；不同台站之间**不能接力**：每个计入的台站都必须由自己的某一条合并覆盖段完整包含整个变暗。
5. 设某站合并覆盖段为 `[c, e)`，变暗时长为 `D`，则该站能完整记录的起点满足
   `c ≤ x` 且 `x + D ≤ e`，即闭整数窗口 `x ∈ [c, e - D]`；再与查询闭区间取交：
   `[max(L, c), min(R, e - D)]`（为空则无贡献）。
6. 把所有台站的起点窗口做端点差分扫描，得到「覆盖台站数 ≥ `min_stations`」的极大连续整数游程。输出区间 `[start_ms, end_ms]` 是**合格起点整数的闭区间**（与分析员起点闭区间同约定），`length_ms = end_ms - start_ms + 1`；`total_ms = Σ length_ms`，即合格起点的格点总数（每个整数起点占 1 ms 格点）。响应同时给出 `exclusive_end_ms = end_ms + 1`（半开跨度端）与 `candidate_start_count = R - L + 1`，方便直接估算发生率（合格机会毫秒数 / 候选毫秒数）。

---

## 2. 用 Docker Compose 启动（推荐交付方式）

```bash
cd /workspace
docker compose up --build -d          # 构建并后台启动，API 监听宿主机 :8000
docker compose ps                     # 健康检查状态
curl -s http://localhost:8000/healthz # {"status":"ok"}
```

- 容器内数据库路径为 `/data/skywatch.db`，由命名卷 `skywatch-data` 持久化；
  可通过环境变量 `SKYWATCH_DB` 覆盖。
- 交互式文档：<http://localhost:8000/docs>（Swagger）与 <http://localhost:8000/redoc>。
- 停止：`docker compose down`；连数据卷一起清除：`docker compose down -v`。

### 可试跑的请求

```bash
# 方式 A：带注释的 curl 全流程（报送→合并→分析→错误更正→有效更正→版本固定→批量复查）
bash examples/try_requests.sh
# 自定义地址：BASE_URL=http://127.0.0.1:8000 bash examples/try_requests.sh

# 方式 B：纯 Python 标准库的断言式试跑（无需 pip 安装任何东西）
python3 examples/demo_stdlib.py http://127.0.0.1:8000
```

`examples/demo_stdlib.py` 每次用带时间戳的新场次，幂等可重复运行；任一断言失败会以非零码退出。

### 本地不使用 Docker 开发/自测

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest httpx
python -m pytest -q                                   # 140 个测试
SKYWATCH_DB=./data/dev.db uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 examples/demo_stdlib.py http://127.0.0.1:8000
python3 scripts/concurrency_check.py http://127.0.0.1:8000 8
```

（本仓库自带的 `.tooling/` 是构建环境里为自测准备的独立虚拟环境与工具，已被 `.gitignore` / `.dockerignore` 排除，不属于交付运行依赖。）

---

## 3. API 一览（前缀 `/api/v1`）

| 方法 | 路径 | 作用 |
|---|---|---|
| `GET` | `/healthz` | 健康检查（含 `SELECT 1` 探活） |
| `GET` | `/` | 服务信息与端点清单 |
| `PUT` | `/sessions/{sid}/stations/{st}/exposures` | **整份报送/更正**某场次某台站的全部曝光（全量替换语义） |
| `POST` | `/reports` | 同上，`session_id`/`station_id` 放在 body |
| `GET` | `/sessions` | 场次列表（版本、台站数、曝光/覆盖段计数） |
| `GET` | `/sessions/{sid}` | 场次详情：台站汇总与版本台账 |
| `GET` | `/sessions/{sid}/stations/{st}/exposures` | 回读本站原始曝光明细（核对用） |
| `GET` | `/sessions/{sid}/stations/{st}/coverage` | 查看本站合并后的连续覆盖段 |
| `GET` | `/sessions/{sid}/versions` | 数据版本台账 |
| `GET` | `/sessions/{sid}/opportunities` | 分析（query 参数：`start_from_ms,start_to_ms,duration_ms,min_stations[,version]`） |
| `POST` | `/sessions/{sid}/opportunities` | 分析（JSON body，可选 `version`） |
| `POST` | `/sessions/{sid}/analyses/batch` | 一次读一份覆盖，批量复查多组 `(duration_ms,min_stations)` |
| `POST` | `/analyses` | 分析别名，`session_id` 放在 body |

### 报送请求示例

```bash
curl -X PUT http://localhost:8000/api/v1/sessions/SOI-001/stations/ST-A/exposures \
  -H 'Content-Type: application/json' -d '{
    "exposures": [
      {"start_ms": 0, "duration_ms": 1000},
      {"start_ms": 500, "duration_ms": 400},
      {"start_ms": 1200, "duration_ms": 1000},
      {"start_ms": 2200, "duration_ms": 100}
    ]
  }'
```

响应（同站重叠/相接已合并，且与原始行在同一事务生效）：

```json
{
  "session_id": "SOI-001", "station_id": "ST-A", "data_version": 1,
  "submitted_count": 4,
  "coverage_segments": [
    {"seg_index": 0, "start_ms": 0, "end_ms": 1000, "length_ms": 1000},
    {"seg_index": 1, "start_ms": 1200, "end_ms": 2300, "length_ms": 1100}
  ]
}
```

### 分析请求与响应示例

```bash
curl 'http://localhost:8000/api/v1/sessions/SOI-001/opportunities?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2'
```

```json
{
  "session_id": "SOI-001",
  "head_version": 3, "served_version": 3, "pinned": false,
  "params": {"start_from_ms": 0, "start_to_ms": 3000, "duration_ms": 200, "min_stations": 2},
  "station_count": 3, "coverage_segment_count": 6,
  "candidate_start_count": 3001,
  "intervals": [
    {"start_ms": 0,    "end_ms": 800,  "length_ms": 801, "exclusive_end_ms": 801},
    {"start_ms": 900,  "end_ms": 1000, "length_ms": 101, "exclusive_end_ms": 1001},
    {"start_ms": 1200, "end_ms": 2100, "length_ms": 901, "exclusive_end_ms": 2101}
  ],
  "total_ms": 1803,
  "qualified_start_count": 1803
}
```

参数校验失败（`duration_ms ≤ 0`、`min_stations < 1`、`start_from_ms > start_to_ms`、
非整数、缺字段、`end_ms ≤ start_ms` 等）由 Pydantic/FastAPI 返回 **422**，
请求不会触碰数据库，旧数据原样保留；未知场次/版本返回 **404**（统一错误体
`{"error":{"code":"NOT_FOUND","message":...}}`）。

---

## 4. 标准试跑场景与手算预期

`examples/` 与测试使用同一三站场景（毫秒）：

| 台站 | 报送曝光 `(start, duration)` | 合并覆盖段（半开） |
|---|---|---|
| ST-A | `(0,1000)`、`(500,400)` 包含重叠、`(1200,1000)`、`(2200,100)` 与前段相接 | `[0,1000)`、`[1200,2300)` |
| ST-B | `(200,1000)`、`(1500,1000)`、`(2500,100)` 相接 | `[200,1200)`、`[1500,2600)` |
| ST-C | `(0,600)`、`(900,800)` | `[0,600)`、`[900,1700)` |

| 复查参数 | 合格起点闭区间 | `total_ms` |
|---|---|---|
| 起点 `[0,3000]`，D=200，K=2 | `[0,800]`、`[900,1000]`、`[1200,2100]` | **1803**（801+101+901） |
| 同上但 K=3 | `[200,400]`、`[1500,1500]`（x=1500 时 C 的 `[1500,1700)` 恰好贴合） | **202** |
| 起点闭区间截到 `[0,500]`，D=200，K=2 | `[0,500]`（x=500 的变暗终于 700，超出查询右端仍计入） | **501** |
| ST-C 整份更正为 `[0,3000)` 后，D=200，K=2 | `[0,1000]`、`[1200,2400]` | **2202** |
| 固定 `version=3` 复查（更正前快照） | 与第一行完全相同 | **1803** |
| 批量 v3：D=100,K=2 | — | **2102**（另两组为 1803、202） |

---

## 5. 实现要点

```
app/
  coverage.py   # 纯算法：半开区间合并 + 起点窗口 + 端点差分扫描（O(N log N)）
  db.py         # SQLite 连接/WAL/建表
  schemas.py    # Pydantic 请求/响应模型与校验
  service.py    # 用例：整份更正事务、版本快照、单次/批量分析、读模型
  main.py       # FastAPI 路由、异常处理、OpenAPI
tests/          # 140 个测试：算法单测（含 120 组随机暴力对拍）+ API 集成测试
examples/       # demo_stdlib.py（断言式试跑）、try_requests.sh（curl 全流程）
scripts/        # concurrency_check.py（活体并发浸泡与快照一致性核对）
Dockerfile     # python:3.11-slim + requirements + healthcheck
docker-compose.yml
requirements.txt
```

**不逐毫秒试算**：每个合并段至多产生一个起点窗口；所有窗口转成 `+1@lo / -1@(hi+1)`
事件，排序后扫描，在相邻事件坐标之间计数恒定，直接切出满足 K 的极大游程。
仓库内 `tests/test_coverage.py` 用 120 个随机小场景把扫描结果与逐点暴力判定对拍，
并含 `[0, 10^12]` 量级的性能用例。

**整份更正的原子性**（`service.replace_station_exposures`）在单个
`BEGIN IMMEDIATE` 事务内完成：

1. Pydantic 先校验整份载荷（任何一条非法 → 422，根本不进事务）；
2. 删除该 `(session, station)` 的旧曝光明细与旧覆盖（**只动本站**）；
3. 写入新明细、写入由新载荷算出的合并覆盖；
4. 场次 `data_version + 1`，写版本台账，并把**整场当前覆盖**复制进
   `coverage_snapshot(version=...)`；
5. 提交。任何异常 `ROLLBACK`，查询方始终看到上一份已提交数据。

**复查一致性**：分析只读物化的 `coverage` / `coverage_snapshot`，不回读原始
曝光明细；一次分析（或一个 batch）只用一条 SELECT 取出该版本的全部覆盖行。
响应带 `head_version` 与 `served_version`；传 `version=N` 即可把多组
`(duration_ms, min_stations)` 的复查固定在同一份已提交数据上——即使期间有新的
更正提交也不受影响。不传则读最新已提交状态。

**并发查询不阻塞更正**：SQLite WAL + `busy_timeout=5000`；每个请求一个连接
（`check_same_thread=False`，连接仅被该请求串行使用），写事务短而集中。

---

## 6. 交付前自测与实测结果

所有命令均在本仓库实际执行（Python 3.11 + 项目虚拟环境，依赖为
FastAPI 0.165.1 / Pydantic 2.14.4 / uvicorn 0.55.0 / httpx 0.29 / pytest 9.2）：

1. **单元 + 集成测试：`python -m pytest -q` → `140 passed`。**
   覆盖：合并/相接/重叠/边界贴合、跨站不能接力、三站场景手算值、闭区间边界、
   变暗末端超出查询范围、120 组随机扫描 vs 暴力对拍、超大区间性能；
   API 覆盖报送/回读/覆盖、GET/POST/batch/别名、422/404、
   非法更正后旧数据不变、整份更正只改本站、清空本站、版本固定与未知版本。
2. **活体示例：** 用 uvicorn 启动最终代码后运行
   `python3 examples/demo_stdlib.py http://127.0.0.1:8011`
   → `✅ ALL 13 HTTP CHECKS PASSED`，输出数字与第 4 节表一致。
3. **curl 全流程：** `BASE_URL=http://127.0.0.1:8011 bash examples/try_requests.sh`
   → 退出码 0；步骤 5/6/7/10/11 的 `total_ms` 分别为 1803 / 202 / 501 / 2202 / 1803，
   非法更正返回 `HTTP 422`。
4. **并发浸泡：** `python3 scripts/concurrency_check.py http://127.0.0.1:8011 8`
   （3 个写线程反复整份替换 ST-A 两种数据形态，6 个读线程连续查询）
   → 8 秒内 **3118 次查询、约 480 个提交版本、0 个错误**；
   对读者观察到的每个版本回读 `?version=N` 比对，**快照不一致数 0**；
   所有 `total_ms` 仅落在两种合法形态的预期值 `{1803, 2401}`。
   自测中曾真实暴露并修复一个跨线程使用 SQLite 连接的 500 问题
   （FastAPI 线程池执行同步端点 vs 依赖建连线程），修复后服务端日志无
   `Traceback`/`500`。
5. **Compose 配置校验：** 用 Docker Compose v2.32.4 独立二进制执行
   `docker compose -f docker-compose.yml config` → 退出码 0，端口/卷/健康检查渲染正确；
   `python -m compileall app scripts examples` 全部通过。

---

## 7. 未完成项与限制（如实说明）

- **本构建环境没有 `docker` CLI / Docker 守护进程**（`which docker` 无结果），
  因此未能在本机真正执行 `docker compose build/up`；已用等价方式完成验证：
  `compose config` 语法校验、与镜像内相同的 `requirements.txt` 在虚拟环境中
  运行 uvicorn 做活体测试、TestClient 全量测试。在装有 Docker 的机器上执行
  第 2 节命令即可做最终容器验收；Dockerfile 仅基于官方 `python:3.11-slim` 并
  在构建时安装锁定版本依赖。
- 按任务范围未实现鉴权、多用户、分页与速率限制；接口假定在可信内网/本地使用。
- 版本快照按「每次更正复制整场覆盖」实现，当前巡测数据规模下开销可忽略；
  若未来单场次更正极其频繁且覆盖段巨大，可再加快照保留/增量策略。
- 时间按调用方给出的整数毫秒语义处理，服务不做时区或历法转换；示例使用相对
  毫秒，真实台账可直接传 Unix  epoch 毫秒。
