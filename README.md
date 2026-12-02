# 抢线船起航裁定通知与异议受理 API（单场）

FastAPI + SQLite 的单场帆船赛起航裁定后端：维护抢线（OCS）名单与「船身完全
退回起航侧 / 再次向赛道过线」两类观察；成绩员给在列抢线船签发**起航裁定通知**
（重新起航判定与所据观察在同一事务内冻结，通知不可变）；船队凭通知号在受理
窗口内提交**异议申请**（每号一单）；裁判凭申请号查原通知并办结；交班时可开
**清单**快照当时待办、按受理顺序分批返回，重启后凭清单号续查。启动后在
`/docs` 可直接交互演示。

> 时间约定：所有时间在库中以 **UTC ISO-8601（毫秒 + `Z`）** 存储；客户端传入
> 不带时区的时间按 UTC 解释。异议受理期限一律以**服务端时钟的入账时刻**为准，
> 可用 `GET /api/time` 或各响应里的 `server_time` 对齐。

---

## 1. 实际实现

### 1.1 技术栈与目录

- Python 3.11+（Docker 镜像基于 `python:3.12-slim`）、FastAPI 0.115、Pydantic v2、
  Uvicorn 0.34；仅依赖 `fastapi` / `uvicorn[standard]` / `pydantic`（见 `requirements.txt`）。
- SQLite 单文件库（默认 `data/ruling.db`，容器内 `/data/ruling.db`，命名卷持久化），
  WAL 模式 + `busy_timeout=15s`；零额外服务。
- Dockerfile + `docker-compose.yml`（含 `ruling-api` 主服务与可选 `verify` 核对服务）。
- `scripts/verify_flow.py`：仅用标准库的端到端核对脚本，全量 74 项断言 + 窗口超时
  5 项断言，覆盖题目要求的「更正后凭旧通知申请」「交班期间办结」「重启续查」。

```
/workspace
├── Dockerfile.................... 容器镜像（依赖、拷贝 app 与 scripts、健康检查）
├── docker-compose.yml............ ruling-api(8000) + 可选 verify profile
├── requirements.txt.............. 锁定版本的 Python 依赖
├── .dockerignore / .gitignore
├── app/
│   ├── main.py................... FastAPI 应用、全部路由、统一错误响应、启动播种
│   ├── schemas.py................ Pydantic 请求模型
│   ├── services.py............... 领域逻辑：重启判定、通知冻结、受理窗口、清单快照
│   ├── db.py..................... SQLite 连接、schema、BEGIN IMMEDIATE 事务
│   ├── errors.py................. ApiError / NotFound / Conflict
│   └── timeutil.py............... UTC 时间解析与序列化
└── scripts/
    └── verify_flow.py............ 端到端核对脚本（运行后生成 verify-report.json）
```

### 1.2 数据模型（SQLite）

| 表 | 作用 | 关键字段 |
|---|---|---|
| `race` | 单场唯一行（`id=1`） | `start_time` 发令时刻等上下文 |
| `ocs_boats` | 抢线名单 | `boat_id` 主键、`note`、`added_at`、`removed_at`（软移除，更正留痕；重新登记可复活） |
| `observations` | 观察记录 | `id`、`boat_id`、`kind` `return`/`outward`、`observed_at`（可倒序补记）、`source`、`created_at/updated_at`、`deleted_at`（软删除） |
| `notices` | **起航裁定通知（不可变）** | `id`(ntc_，通知号)、`boat_id`、`issued_at`（签发入账时刻，申请期限锚点）、`application_deadline`、`restarted`、`restart_at/return_at`、`outward/return_observation_id`、`basis_observation_ids`、`dataset_fingerprint`、`snapshot_json`（船+当时全部有效观察+判定的完整冻结快照） |
| `applications` | 异议申请 | `id`(apn_，申请号)、`notice_id` **UNIQUE**（每号一单）、`statement`、`submitted_by`、`submitted_at`（服务端入账时刻）、`status` `open/closed`、`closed_at`、`resolution`、`handled_by` |
| `handover_sheets` | 交班清单头 | `id`(sht_，清单号)、`note`、`item_count`、`created_at`（开单时刻） |
| `handover_sheet_items` | 清单行（开单瞬间待办快照） | `sheet_id`、`seq`（按受理顺序从 1 编号，`UNIQUE(sheet_id,seq)`）、`application_id`、`status_snapshot`（开单时状态，恒为 open） |

### 1.3 核心业务语义

**重新起航判定（读时重算，倒序补记/更正后立即变化）**

1. 取某船所有未删除观察，按 `observed_at` 升序；
2. 对每条 `outward`，找是否存在 `observed_at` 不晚于它的 `return`；
3. 第一条满足条件的 `outward` 的时刻即**重新起航时刻**，所据退回取其之前最近的
   一条 `return`（响应同时给出两个观察 id）；
4. 没有任何「退回后过线」则 `restart = null`（不构成重新起航）。

**起航裁定通知（题目关键要求：判定与所据观察来自同一份已入账数据）**

- 签发在**单个 `BEGIN IMMEDIATE` 事务**内完成：读取当前有效观察 → 计算重启判定
  → 把判定字段与整份观察快照一并写入 `notices`。并发的名单/观察更正无法插入
  「读取」与「入账」之间，因此通知里的判定与所据观察天然来自同一份数据；
- 通知行一经写入**不可变**：更正名单或观察、另发通知都只新增/改动其他表，
  旧通知的判定、观察快照、`issued_at` 与 `application_deadline` 全部照旧；
- 省略 `boat_id` 时面向当前在列全部抢线船各发一份；空名单返回
  `409 EMPTY_RECALL_LIST`；给已移除的船签发返回 `404 BOAT_NOT_IN_LIST`，
  但其历史通知仍可按通知号查询。

**异议申请（凭通知号、服务端入账时刻判窗口、每号一单）**

- 通知号不存在 → `404 NOTICE_NOT_FOUND`；
- 同一 `notice_id` 已有申请 → `409 APPLICATION_ALREADY_EXISTS`，不产生第二单
  （`applications.notice_id UNIQUE` + 事务内查重 + 插入 `IntegrityError` 兜底三重保证）；
- 窗口判定：`now(服务端) - notice.issued_at < 1200s`（**严格小于** 20 分钟）才受理；
  满窗口 → `409 APPLICATION_WINDOW_CLOSED`，响应 `details` 含 `elapsed_seconds`、
  `window_seconds`、`deadline`，且**不写申请**；
- 因为旧通知不可变，即使名单/观察已更正，船队在旧通知期限内仍可凭**旧通知号**
  成功申请，申请内嵌的原通知保留当时判定与观察。

**裁判办结**

- `GET /api/applications/{id}` 凭申请号返回申请并**内嵌原通知不可变快照**；
- `POST /api/applications/{id}/close` 办结（body 可整体省略，默认
  `resolution=other`）；已办结再次办结 → `409 APPLICATION_ALREADY_CLOSED`，
  原办结结果不变。

**交班清单（开单快照、分批返回、办结留痕、另开新单）**

- `POST /api/handover/sheets` 在一个事务内把开单瞬间**全部 `open` 申请**按受理
  顺序（`submitted_at` 升序）快照为清单行并从 1 编号，首批随响应返回；
- `GET /api/handover/sheets/{id}?after_seq=&limit=` 游标分批：仅当本页取满且
  其后还有行时才返回 `next_cursor`，末页为 `null`；
- 清单行**不可变**：交班期间申请被办结，原清单仍保留该行与开单时的
  `status_snapshot=open`，同时每行附带 `current_status/current_resolution` 实时
  状态便于接班核对；要查「最新待办」须**另开一份新清单**（序号重新从 1 开始）；
- 清单头、清单行、申请全部落 SQLite，进程重启后凭清单号/申请号即可续查。

**并发**

- 每请求独立 SQLite 连接；WAL + `busy_timeout`；所有写操作 `BEGIN IMMEDIATE`
  提前取写锁；核对脚本以 8 线程并发对同一通知号提交申请，结果恰好 1 个 `201`、
  其余 `409`，无 5xx、无传输错误。

### 1.4 API 一览（18 个路径 / 19 条路由）

| 分组 | 方法与路径 | 说明 |
|---|---|---|
| meta | `GET /health` | 健康检查（Docker healthcheck 用） |
| meta | `GET /api/time` | 服务端当前时间与受理窗口秒数 |
| race | `GET /api/race` | 单场上下文 |
| race | `POST /api/race/start` | 登记发令时刻（可省略，取服务端当前时间） |
| race | `POST /api/admin/reset` | 清空全部业务数据并复位（演示/核对用，无鉴权） |
| 名单 | `GET /api/recall/list?include_removed=` | 抢线名单 |
| 名单 | `POST /api/recall/boats` | 登记抢线船（幂等；移除后重新登记复活） |
| 名单 | `DELETE /api/recall/boats/{boat_id}` | 更正移除（观察与历史通知保留） |
| 名单 | `PUT /api/recall/list` | 整单替换名单（字符串或 `{boat_id,note}` 混合） |
| 观察 | `GET /api/observations?boat_id=&kind=&include_deleted=` | 查询观察（事件时刻升序、默认排除软删） |
| 观察 | `POST /api/observations` | 登记单条观察（可倒序补记；船须在列） |
| 观察 | `GET/PATCH/DELETE /api/observations/{id}` | 单条查/改/软删（不影响已发通知快照） |
| 成绩员 | `GET /api/scoring/restart-times` | 各在列船的实时重新起航判定 |
| 通知 | `POST /api/notices` | 签发通知（单船或在列全船；同事务冻结，不可变） |
| 通知 | `GET /api/notices?boat_id=` / `GET /api/notices/{id}` | 列通知 / 按号查原通知（含快照） |
| 异议 | `POST /api/applications` | 凭通知号提交异议（窗口内、每号一单） |
| 异议 | `GET /api/applications?status=open/closed` | 受理顺序列出申请（可过滤待办） |
| 异议 | `GET /api/applications/{id}` | 裁判凭申请号查申请及原通知 |
| 异议 | `POST /api/applications/{id}/close` | 裁判办结（空 body 亦可；重复办结 409） |
| 交班 | `POST /api/handover/sheets` | 开清单快照当前待办，返回首批 |
| 交班 | `GET /api/handover/sheets` / `GET /api/handover/sheets/{id}` | 清单列表 / 按号分批续查 |

统一错误体：`{"error":{"code":"...","message":"...","details":{...}}}`。
主要错误码：`VALIDATION_ERROR`(422)、`NOTICE_NOT_FOUND`/`APPLICATION_NOT_FOUND`/
`SHEET_NOT_FOUND`/`OBSERVATION_NOT_FOUND`/`BOAT_NOT_IN_LIST`(404)、
`APPLICATION_ALREADY_EXISTS`/`APPLICATION_WINDOW_CLOSED`/
`APPLICATION_ALREADY_CLOSED`/`EMPTY_RECALL_LIST`(409)。

### 1.5 与题目要求的对应

| 题目要求 | 实现位置 | 验证 |
|---|---|---|
| 给在列抢线船签发通知，判定与所据观察来自同一份已入账数据 | `services.issue_notices/_issue_one_notice` 单事务读-算-冻结 | B1–B4、F 并发 |
| 通知不可变；更正名单/观察、另发通知后旧通知内容与期限照旧 | `notices` 只插不改 + `snapshot_json` | B9–B20 |
| 船队凭通知号申请，按服务端入账时刻未满 20 分钟才受理 | `services.submit_application` 严格小于窗口 | C2/C5、H2/H3 |
| 每号只收一单 | `notice_id UNIQUE` + 事务查重 + IntegrityError 兜底 | C6/C7、F1–F3 |
| 更正后凭旧通知申请 | 旧通知冻结、期限锚定 `issued_at` | C2（在 B9 删除退回之后） |
| 裁判凭申请号查原通知并办结 | `GET /applications/{id}` 内嵌通知、`.../close` | D1–D6 |
| 交班开清单、按受理顺序分批返回开单时待办 | `handover_sheets(_items)` + 游标分页 | E1–E6 |
| 中途办结仍留原清单，查最新待办另开一份 | 清单行不可变 + 实时状态列 + 新清单 | E7–E13 |
| 受理/办结照常、重启后凭清单号续查 | 全量落 SQLite + 重启实测 | E 系列 + 重启实测 |
| Docker Compose 启动、`/docs` 办理 | `Dockerfile`、`docker-compose.yml`、`/docs` | 见第 2、3 节 |

---

## 2. 启动

### 2.1 Docker Compose（题目指定方式，推荐）

```bash
# 在 /workspace（本目录）下
docker compose up --build -d          # 构建并后台启动 ruling-api
docker compose ps                     # 健康状态
docker compose logs -f ruling-api      # 看日志

# 浏览器打开 Swagger 办理
open http://localhost:8000/docs      # 或直接访问 http://localhost:8000/ （会跳转 /docs）
```

- 数据保存在命名卷 `ruling-data`（容器内 `/data/ruling.db`），`docker compose down`
  （不加 `-v`）后数据保留；`docker compose down -v` 可彻底清除。
- 受理窗口由环境变量 `APPLICATION_WINDOW_SECONDS` 控制，默认 `1200`（20 分钟）。
- 首次启动且库为空时 `SEED_DEMO=1` 播种演示数据：抢线船 `GBR-1`（有退回后过线，
  构成重启）、`FRA-2`（仅过线无退回，不构成重启），便于在 `/docs` 直接签发通知。
- 容器内运行同一套端到端核对（会调用 reset 复位数据）：

```bash
docker compose run --rm verify
```

### 2.2 无 Docker 时的本地等效运行（本交付环境实际采用）

当前沙箱内没有 `docker`/`dockerd`/`podman` 与 `/var/run/docker.sock`，无法执行
Compose；为完成真实验证，使用与 `requirements.txt` 相同的锁定版本，以与
Dockerfile 相同的 Uvicorn 命令启动：

```bash
pip install --user -r requirements.txt
RULING_DB=./data/ruling.db SEED_DEMO=1 \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另一个终端：
python3 scripts/verify_flow.py
```

核对脚本只用标准库，可直接用系统 Python 运行；`MODE=expiry` 配合短窗口实例
（`APPLICATION_WINDOW_SECONDS=3`）验证窗口超时拒绝路径。

---

## 3. `/docs` 演示路线（建议顺序）

Swagger UI 中每个端点都可「Try it out」。也可用 curl：

```bash
BASE=http://localhost:8000

# 1) 看服务端时间与受理窗口
curl -s $BASE/api/time

# 2) 登记抢线船与两条观察（先退回、后再次过线 -> 构成重新起航）
curl -s -X POST $BASE/api/recall/boats -H 'Content-Type: application/json' -d '{"boat_id":"GBR-1"}'
curl -s -X POST $BASE/api/observations -H 'Content-Type: application/json' \
  -d '{"boat_id":"GBR-1","kind":"return","observed_at":"2026-12-02T09:00:10Z"}'
curl -s -X POST $BASE/api/observations -H 'Content-Type: application/json' \
  -d '{"boat_id":"GBR-1","kind":"outward","observed_at":"2026-12-02T09:00:20Z"}'

# 3) 成绩员查实时判定 / 签发裁定通知（通知号在返回的 id 字段）
curl -s $BASE/api/scoring/restart-times
curl -s -X POST $BASE/api/notices -H 'Content-Type: application/json' -d '{"boat_id":"GBR-1"}'

# 4) 船队凭通知号在 20 分钟内提交异议
curl -s -X POST $BASE/api/applications -H 'Content-Type: application/json' \
  -d '{"notice_id":"<ntc_...>","statement":"我队认为退回时刻有误","submitted_by":"GBR-1-team"}'

# 5) 裁判凭申请号查原通知并办结
curl -s $BASE/api/applications/<apn_...>
curl -s -X POST $BASE/api/applications/<apn_...>/close -H 'Content-Type: application/json' \
  -d '{"resolution":"upheld","resolution_note":"录像复核成立","handled_by":"judge-1"}'

# 6) 交班开清单、分批续查
curl -s -X POST $BASE/api/handover/sheets -H 'Content-Type: application/json' -d '{"note":"白班交夜班"}'
curl -s "$BASE/api/handover/sheets/<sht_...>?limit=20&after_seq=0"
```

---

## 4. 验证记录（交付前已实际执行）

### 4.1 自动化端到端核对

- 全量：`python3 scripts/verify_flow.py` → **74 PASS / 0 FAIL**（约 0.4s），报告见
  `scripts/verify-report.json`（运行生成，已被 `.gitignore` 忽略）。覆盖场景：
  - **A 名单/观察与实时判定（8 项）**：倒序补记（先 `outward` 后补更早 `return`）
    使 `restart` 由 `null` 变为确定时刻；给不在列的船登记观察 `404`；重复登记幂等。
  - **B 通知签发与不可变（20 项）**：单船/全船签发、通知号格式、判定与两个所据
    观察 id、快照冻结全部观察与申请期限；删除退回观察后实时判定变 `null` 而**旧
    通知仍 `restarted=true`、快照仍含被删观察、期限不变**；移除船后其旧通知仍可
    查；另发新通知反映更正后现状（`restarted=false`）且与旧通知不同号。
  - **C 异议受理（11 项，题目指定试项）**：不存在通知号 404；**在 B9 删除退回
    之后凭旧通知号仍申请成功**（内嵌原通知 `restarted=true`）；同号第二单 409 且
    不入库；受理顺序；同船另一份新通知可独立申请。
  - **D 裁判办结（6 项）**：凭申请号查原通知快照、404、办结 `closed`、重复办结
    409、空 body 默认 `other`。
  - **E 交班清单（15 项，题目指定试项）**：开单快照待办按受理顺序编号、游标
    分批与末页 `next_cursor=null`；**交班期间办结后申请仍留原清单（快照 open）
    且实时状态显示 closed**；另开新清单只剩当前待办、序号重新从 1 开始；空待办
    开空清单；清单号 404。
  - **F 并发（5 项）**：8 线程并发同号申请恰有 1 个 201；6 线程并发办结恰有 1 次
    成功；4 线程并发开清单全部 201；无 5xx/传输错误。
  - **G 元信息（4 项）**：`/health`、`/api/time`、`/docs`（Swagger HTML）、
    `/openapi.json` 含全部 18 个预期路径。
- 窗口超时：`APPLICATION_WINDOW_SECONDS=3` 起独立实例，
  `MODE=expiry python3 scripts/verify_flow.py` → **5 PASS / 0 FAIL**：等待窗口
  过后申请被 `409 APPLICATION_WINDOW_CLOSED`，详情含 `elapsed/window/deadline`，
  被拒申请不入库。
- **重启持久化实测**：在同一 `RULING_DB` 文件上停掉进程再启动，重启前的 7 份
  通知、5 条申请、7 张清单全部保留；凭重启前记录的清单号仍可游标分批续查
  （含条目的清单 `next_cursor` 正确、行内实时状态为 closed），凭申请号仍可取回
  内嵌的原通知快照。
- 边界补充：空名单签发 `409 EMPTY_RECALL_LIST`、空 `statement` `422`、无观察船
  通知 `restarted=false` 且快照观察为空、根路径 `/` 返回 307 跳转 `/docs`、
  窗口内立即申请受理、同号第二单 409。
- 工程检查：`python3 -m compileall app scripts` 通过；`docker-compose.yml` 经
  YAML 解析核对服务、卷、环境变量与 verify 命令；`/docs` 与 `/openapi.json`
  对运行中的服务返回 200。

### 4.2 核对中发现并修复的真实问题

1. **清单分页末页误报游标**：初版 `next_cursor` 仅按「本页是否取满」返回，取满
   但已是最后一行时仍给出游标。修复为取满后再查是否存在更大 `seq` 的行，末页
   游标返回 `null`（E5 回归通过）。
2. **核对脚本的断言问题（非服务端缺陷）**：毫秒序列化与秒级入参的严格相等
   比较、把 FastAPI 幂等 201 误判为应返回 200、同刻 `id` 排序断言、用 JSON 调用
   解析 HTML 的 `/docs` 检查——均改为容差比较/状态码兼容/按 `issued_at` 比较/
   原始文本包含 `swagger` 检查。
3. **并发兜底加固**：异议插入在事务查重之外，再补 `sqlite3.IntegrityError`
   → `409 APPLICATION_ALREADY_EXISTS` 映射，避免极端竞争下冒出 500。

### 4.3 未在本环境执行的验证（如实说明）

- 本沙箱**没有 Docker 运行时**（无 `docker`/`docker compose`/`podman` 二进制，
  无 `/var/run/docker.sock`，当前用户无 sudo），因此**未实际执行
  `docker compose build/up` 与镜像内 `verify` 服务**。Dockerfile 与 Compose 已按
  标准写法编写并通过静态 YAML 解析；应用逻辑已用 `requirements.txt` 中同一批锁定
  版本（FastAPI 0.115.6 / Uvicorn 0.34.0 / Pydantic 2.10.4）在 Python 3.11 下以
  相同 Uvicorn 命令实跑，全量 74 项与超时 5 项核对全部通过。建议在有 Docker 的
  环境补跑：`docker compose up --build -d` → 打开 `/docs` →
  `docker compose run --rm verify`。

---

## 5. 待补内容 / 已知限制

1. **鉴权与角色**：当前无登录/权限，成绩员、船队、裁判共用同一 API；
   `/api/admin/reset` 与所有写接口在生产部署前必须加认证授权（OIDC/API Key +
   角色），并建议把 reset 限制为本地/运维操作或移除。
2. **Docker 路径待在真实 Docker 环境复核**：镜像构建、Compose 启动、命名卷权限、
   容器内 `verify` profile 尚未在本机执行（见 4.3）。
3. **单场模型**：`race` 固定单行，面向「一场比赛」；多场次/多赛场、历史归档与
   队伍主数据需要扩展（当前船号为自由字符串）。
4. **窗口与时间信任**：20 分钟阈值经 `APPLICATION_WINDOW_SECONDS` 可调（生产应
   保持 1200）；事件时间由客户端上报（倒序补记是明确需求），未做未来时间等合理
   性校验；服务端时钟仅用于通知签发锚点与受理窗口。多实例部署需保证时钟同步。
5. **观察配对的边界语义**：多轮 return/outward 时，重启取「最早存在前置 return
   的 outward」，所据退回取该过线前最近一条 return；若业务要求严格的单循环状态
   机（一次退回只对应一次过线），可再加序列校验或显式状态字段。
6. **通知体量**：每份通知快照内嵌该船当时全部有效观察，单船观察量极大时会放大
   写放大；当前单场规模无虞，必要时可改为快照引用 + 独立冻结表。
7. **测试与工程化**：目前是黑盒端到端脚本，尚无 pytest 单元测试、CI、覆盖率与
   前端界面；`/docs` 是 Swagger 办理界面而非裁判大屏/移动端。后续可补
   pytest + TestClient 单测、GitHub Actions 与只读看板。
8. **存储与备份**：SQLite 单文件适合单场低并发；建议定期备份 `/data/ruling.db`，
   高并发多裁判场景可迁移 Postgres（数据访问集中在 `app/db.py`/`services.py`）。

---

## 6. 交付文件核对

```
app/__init__.py  app/main.py  app/schemas.py  app/services.py
app/db.py  app/errors.py  app/timeutil.py
scripts/verify_flow.py
Dockerfile  docker-compose.yml  requirements.txt
.dockerignore  .gitignore  README.md
```

工作区为 git 仓库 `main` 分支；以上为本次新增/修改的未提交改动（按约定未自动
commit）。运行核对后生成的 `scripts/verify-report.json` 与 `__pycache__`、
`data/`、`*.db*`、`.venv/` 均已被 `.gitignore`/`.dockerignore` 排除。
