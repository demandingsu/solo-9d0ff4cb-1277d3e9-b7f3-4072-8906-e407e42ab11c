# 冲线回看定位 API — 交付说明

任务：为步行赛计时 API 增加裁判复看冲线画面的**回看定位 API**。提交选手号、
冲线前后回看毫秒数（各 ≥ 500）与各录像文件的编号 / 主钟起点 / 时长；以现有
完赛判定选中的终点卡校正时刻为准；整窗连续覆盖、同一时刻只播一次、冲线前后
各 500ms 由同一文件覆盖；满足时返回**片段数最少**的播放单（文件编号 + 片内
起止毫秒）；未完赛、录像缺口、整窗可覆盖但关键画面必须换片时返回对应原因且
不发播放单；定位取数时刻快照语义；生成期间补传与校时不受阻；Docker Compose
启动并在 `/docs` 可演示。

## 1. 需求对照

| 需求 | 落地位置 |
| --- | --- |
| 新增回看定位 API | `POST /replay/locate`（`app/main.py`），另挂兼容别名 `/replay`、`/replay/position`、`/api/replay/locate`、`/api/replay` |
| 提交选手号、前后毫秒（各 ≥500）、文件编号/主钟起点/时长 | `app/schemas.py::ReplayLocateRequest / ReplayRecordingIn`，`before_ms/after_ms` 均 `ge=500`，文件 `duration_ms>0`、`file_id` 同次提交唯一（422） |
| 以现有完赛判定选中的终点卡校正时刻为准 | 路由直接调用既有 `services.judge_bib(..., at_ms=as_of)`，取 `used[-1]`（站序最大的末站终点卡）的 `corrected_ms`；响应 `finish` 回显 punch_id/站名/站序/local/offset/corrected |
| 整段回看窗连续覆盖 | `app/replay.py::find_gaps`（区间合并 + 扫窗），有缺口 → `recording_gap` 并回 `gaps` |
| 同一时刻只播一次 | 播放单按切点首尾相接的**划分**构造（相邻段 `master_end == 下一段 master_start`，无主钟区间重叠），`verify_partition` 自检；重叠录像的重叠区只分配给先播段 |
| 冲线前后各 500ms 同一文件覆盖 | 关键区间 `K=[T-500,T+500]`；要求存在 `s_f ≤ K0 且 e_f ≥ K1` 的文件，并强制关键段由该文件承载；无 → `key_requires_switch` |
| 片段数最少 + 列出文件编号与片内起止 | `replay.plan_window`：枚举全部关键候选文件，关键段最大延伸 + 两侧最少段贪心，取总段数最小；每段输出 `file_id/in_start_ms/in_end_ms/master_start_ms/master_end_ms` |
| 三类拒绝返回原因、不发播放单 | 统一 200 信封 `{ok:false, reason, message, playlist:null, ...}`，原因码 `not_finished / recording_gap / key_requires_switch` |
| 生成期间补传、校时照常提交 | 定位为无状态纯计算 + 单次只读判罚，不加锁；SQLite WAL 读写不互斥；`tests/test_replay.py::test_replay_concurrent_writes_and_locates` 与 `scripts/replay_demo.py` 第 9 节并发实测通过 |
| 一次定位以开始取数时已入库打卡与当时生效时差为准 | 端点首行确定 `as_of_ms`（支持 `?at_ms=` 模拟，与既有端点一致），判罚用该时刻生效的时差版本；请求级 Session 在 SQLite WAL 下的读快照覆盖“开始取数时已入库”的数据；响应回显 `as_of_ms` 与所用终点卡 |
| Docker Compose 启动、`/docs` 演示 | `docker-compose.yml` / `Dockerfile` 原样可用（未改依赖）；`/docs` 已含新接口、中文说明与两组请求示例；`README.md` 给出逐条 Swagger/curl 操作步骤与 `scripts/replay_demo.py` |
| 实测重叠录像 + 校时使关键段失去单片覆盖 | `scripts/replay_demo.py` 场景 4→5、`tests/test_replay.py::test_replay_real_time_correction_breaks_key_single_file` 等，真实 HTTP + 真实墙钟复现，见第 5 节 |

## 2. 改动文件

**新增**

- `app/replay.py`（约 350 行）：录像/片段/计划数据结构、区间合并与缺口扫描、
  最少段贪心铺段、带单片关键约束的最优播放单规划器、播放单不变量自检。
  纯 Python（仅标准库 dataclasses），不依赖 FastAPI/SQLAlchemy，可直接单测。
- `tests/test_replay.py`（20 个测试用例/参数化共 20 项）：校验、三类拒绝、
  精确片内偏移、重叠去重、约束最优（3 段反例）、快照 `at_ms`、真实校时致关键
  段失效、别名路由/OpenAPI、并发混合请求、边界相接、**600 个随机小实例与暴力
  DP 最优解对拍**、确定性 tie-break。
- `scripts/replay_demo.py`（仅标准库）：对运行中的服务做 9 组场景、32 条断言
  的端到端实测，含题面指定的重叠+校时关键段失效与并发。
- `DELIVERY.md`：本说明。

**修改**

- `app/schemas.py`：新增 `ReplayRecordingIn / ReplayLocateRequest /
  ReplayFinishCard / ReplayWindow / ReplaySegment / ReplayGap /
  ReplayLocateResponse`（含字段约束、文件编号唯一校验、Swagger 示例）。
- `app/main.py`：新增“回看定位”路由与响应装配 `_build_replay_response`
  （主路径 `/replay/locate` 加 4 个隐藏兼容别名）；应用版本 1.0.0 → 1.1.0，
  接口描述补充新能力；既有路由与判罚代码**未改动**。
- `README.md`：接口表新增一行；新增“冲线回看定位 `POST /replay/locate`”
  专章（契约、原因码、`/docs` 五步演示、脚本）；更新测试与目录结构。

**未改动**：`app/services.py`（判罚引擎原样复用）、`app/db.py`、
`app/models.py`、`Dockerfile`、`docker-compose.yml`、`requirements.txt`
（新功能无第三方依赖）、原有 10 个测试与 `scripts/e2e_demo.py`。

## 3. 接口契约摘要

`POST /replay/locate?at_ms=<可选>`

```json
// 请求
{
  "bib": "BIB-REV",
  "before_ms": 2000,            // >= 500
  "after_ms": 3000,             // >= 500
  "recordings": [
    {"file_id": "CAM-A", "start_ms": 1700000000000, "duration_ms": 6200},
    {"file_id": "CAM-B", "start_ms": 1700000005800, "duration_ms": 6200}
  ]
}
```

成功（HTTP 200）：

```json
{
  "ok": true, "reason": null,
  "message": "已生成 2 段播放单：关键画面由文件 'CAM-A' 单片覆盖……",
  "bib": "BIB-REV", "as_of_ms": 1700000005999,
  "finish": {"punch_id": 2, "station": "finish", "seq": 2,
             "local_ms": 1700000005000, "offset_ms": 0,
             "corrected_ms": 1700000005000},
  "window": {"finish_ms": 1700000005000, "before_ms": 2000, "after_ms": 3000,
             "start_ms": 1700000003000, "end_ms": 1700000008000,
             "key_start_ms": 1700000004500, "key_end_ms": 1700000005500},
  "key_file_id": "CAM-A", "segment_count": 2,
  "playlist": [
    {"seq": 1, "file_id": "CAM-A", "in_start_ms": 3000, "in_end_ms": 6200,
     "master_start_ms": 1700000003000, "master_end_ms": 1700000006200},
    {"seq": 2, "file_id": "CAM-B", "in_start_ms": 400, "in_end_ms": 2200,
     "master_start_ms": 1700000006200, "master_end_ms": 1700000008000}
  ],
  "gaps": [], "missing_stations": [], "stored_punches": 2
}
```

拒绝（HTTP 200）：`ok=false`、`reason ∈ {not_finished, recording_gap,
key_requires_switch}`、`playlist=null`，并带中文 `message` 与相应诊断
（`missing_stations` / `gaps` / `window`）。输入非法 → 422；赛事未初始化 →
409（与既有端点一致）。业务拒绝采用 200 信封，与既有 `GET /results` 对 DNF
返回 200 + `status:"dnf"` 的约定一致。

时间换算约定：文件主钟区间为闭区间 `[start_ms, start_ms+duration_ms]`，
段内偏移满足 `master = file.start_ms + in_*_ms`；相邻段在切点相接
（前段 `master_end` = 后段 `master_start`），切点是换片边界，播放区间按
半开 `[start,end)` 理解即任意主钟毫秒至多播放一次。响应同时给出片内与主钟
坐标，便于播放器集成时核对。

## 4. 规划算法与最优性

1. 由终点卡 T 得 `L=T-before`、`R=T+after`、`K0=T-500`、`K1=T+500`
   （生产路径前后余量恒 ≥500，故 `L≤K0`、`R≥K1`）。
2. 合并录像区间扫描 `[L,R]`：存在缺口即 `recording_gap`（回报每段缺口端点）。
3. 求 `Key = {f : s_f ≤ K0 且 e_f ≥ K1}`；为空即 `key_requires_switch`。
4. 对每个 `f ∈ Key`：把关键段在 f 内取**最大**范围
   `[a,b]=[max(L,s_f), min(R,e_f)]`（必含 K）；左侧 `[L,a]`、右侧 `[b,R]`
   分别用贪心铺段——当前游标处选“覆盖游标且主钟终点最远”的文件（并列按
   请求顺序），段截到 `min(文件终点, 目标端点)`。候选总段数 =
   左段数 + 1（关键段）+ 右段数，取最小者；并列保留请求顺序最前者。
5. 构造后用 `verify_partition` 校验首段起于 L、末段止于 R、相邻段无重叠/
   无缺口、K 恰由一个段完整覆盖；不过则不发播放单（防御分支）。

最优性论证：任一合法播放单的关键 1000ms 必由某个 Key 文件的一段承载；固定
该文件时，关键段向文件边界最大延伸只会缩短两侧待铺区间、不会增加段数；单侧
分区的“最远终点贪心”是经典最少段区间覆盖最优解；枚举全部 Key 文件即覆盖所有
可能的关键片选择，故所得段数为全局最小。测试中另写了离散整数坐标上的暴力
DP（枚举关键段 `[p,q]` + 两侧 `min_tile` DP）作为独立 oracle，600 个随机
实例（1–5 个随机区间文件、随机 T/余量）规划器段数与暴力最优**全部相等**，
且所有结果通过分区不变量校验。

## 5. 实测结果（在本交付沙箱真实执行）

环境：Python 3.11.2，依赖按 `requirements.txt` 固定版本用随仓库的 uv 缓存
离线装入 `.venv`（fastapi 0.115.6 / sqlalchemy 2.0.36 / pydantic 2.10.4 /
pytest 8.3.4 等，与 Dockerfile 同一组钉版）；以容器同款命令
`uvicorn app.main:app --host 127.0.0.1 --port 8000` 启动后跑实测。

**5.1 单元/规则测试**

```
$ .venv/bin/python -m pytest tests/ -q
30 passed, 1 warning in ~2.0s
```

其中原有 10 个计时规则测试全部保持通过，新增 20 项回看测试全部通过。

**5.2 端到端回看实测 `scripts/replay_demo.py`（对 :8000 真实 HTTP 服务）**

```
$ .venv/bin/python scripts/replay_demo.py
[PASS] ... （共 32 条断言，0 FAIL）
全部实测断言通过 ✔  回看定位场景（含重叠录像+校时致关键段单片覆盖丢失）已验证。
exit=0
```

**5.3 题面指定情形的实测数据（重叠录像 + 校时使关键段失去单片覆盖）**

造数（固定 GUN=1700000000000，两站 cp1→finish）：

- `BIB-REV`：cp1 卡 `local=G+1000`；终点卡 `local=G+5000`；
- 录像：`CAM-A=[G, G+6200]`（start=G,dur=6200），
  `CAM-B=[G+5800, G+12000]`（start=G+5800,dur=6200），重叠 400ms；
- 裁判对**终点站**提交时差更正 `0 → +1000`，`effective_from_ms=G+6000`
  （2023 年固定时刻，相对实测时 2026-12 的墙钟早已生效；脚本用
  `?at_ms=G+5999` 复现校时前视角，用默认当前时刻复现校时后视角）。

校时前（`at_ms=G+5999`，终点卡 T=G+5000，offset=0）请求
`before=2000, after=3000` → 窗 `[G+3000,G+8000]`、K=`[G+4500,G+5500]`
（CAM-A 单片覆盖）。响应 `ok=true, segment_count=2, key_file_id=CAM-A`：

| 段 | 文件 | 片内起 | 片内止 | 主钟区间 |
| --- | --- | --- | --- | --- |
| 1 | CAM-A | 3000 | 6200 | [G+3000, G+6200] |
| 2 | CAM-B | 400 | 2200 | [G+6200, G+8000] |

重叠区 `[G+5800,G+6200]` 只由 CAM-A 播放；CAM-B 从切点 G+6200 开始，
同一时刻不播两次；2 段已是最少（无单文件覆盖整窗：A 止于 G+6200、B 起于
G+5800>G+3000）。

校时后（默认当前时刻，终点卡 offset=+1000，T=local G+5000+1000=**G+6000**）
同一请求 → 窗 `[G+4000,G+9000]` 仍被两文件连续覆盖（`gaps=[]`），但关键
区间变为 `K=[G+5500,G+6500]`：CAM-A 止于 G+6200 < K1，CAM-B 起于
G+5800 > K0，**无单文件覆盖 K**。实测响应：

```json
{ "ok": false, "reason": "key_requires_switch", "playlist": null,
  "finish": {"station": "finish", "offset_ms": 1000, "corrected_ms": 1700000006000},
  "window": {"start_ms": 1700000004000, "end_ms": 1700000009000,
             "key_start_ms": 1700000005500, "key_end_ms": 1700000006500},
  "gaps": [] }
```

即“重叠录像 + 校时移动终点卡”确实使关键 1000ms 失去单片覆盖，API 按要求
返回原因、不发播放单。其余实测：缺口用例回报
`gaps=[{start:G+4000,end:G+6000}]` 且 `reason=recording_gap`；
`BIB-DNF`（仅 cp1）返回 `not_finished`、`missing_stations=["finish"]`；
单文件 1 段用例片内精确为 `[5500,6500]`；并发段 12 个线程混合 6 补传 +
6 定位、主线程同时提交 cp1 时差更正，12 个请求状态全为 200/201、并发打卡
入库、更正生效（`cp1 active_offset_ms=50`）。

**5.4 回归与文档**

- 原计时端到端脚本 `scripts/e2e_demo.py` 对同一服务重跑：`全部断言通过 ✔`，
  exit=0（乱序补传、同站多刷、定时校时、DNF、审计均不受影响）。
- `GET /docs` → 200；`GET /openapi.json` 含 `/replay/locate`（tags
  `["回看定位"]`）、四个新 schema 与两组请求示例；别名路由经 TestClient
  实测均 200。
- `docker-compose.yml` 已用 YAML 解析校验（服务 `timing-api`、卷
  `timing-data`、健康检查齐全）；`.dockerignore` 已排除 `.venv/data/缓存`。

## 6. 复现方式

```bash
cd timing-api
# 方式 A（要求本机有 Docker）：
docker compose up --build          # http://localhost:8000/docs
# 按 README「从 /docs 演示定位」五步操作；或另开终端：
python scripts/replay_demo.py

# 方式 B（本沙箱实际采用，无 Docker）：
python -m venv .venv && .venv/bin/pip install -r requirements.txt
TIMING_DB_PATH=./data/local.db .venv/bin/uvicorn app.main:app --port 8000
.venv/bin/python -m pytest tests/ -q
.venv/bin/python scripts/replay_demo.py
```

## 7. 未完成项 / 已知限制

1. **未能在本沙箱实际执行 `docker compose up --build`**：该环境没有
   `docker`/`docker compose`/容器运行时与 `/var/run/docker.sock`，当前用户
   非 root（无 sudo）且禁止 user namespace（`unshare -U` Operation not
   permitted），无法安装/启动 Docker 守护进程。已用与 Dockerfile 完全相同
   的 Python 3.11 + 钉版依赖 + 容器同款 uvicorn 命令完成等价运行验证；
   `Dockerfile`/`docker-compose.yml` 本次未改动。请在具备 Docker 的环境执行
   第 6 节方式 A 做最终复验（脚本与测试均可直接运行）。
2. **未做真实视频解码/播放器联调**：交付物是时间轴播放计划（文件编号 +
   片内毫秒起止），沙箱内没有真实录像文件与播放端；片内/主钟换算约定为
   `master = file.start_ms + in_offset`，端点采用毫秒整数闭区间、切点相接
   （半开播放语义）。若裁判播放器对 out-point 采用“含端点/减一帧”约定，
   集成时只需在渲染层统一端点约定，规划算法与段数不变；响应已同时给出
   `master_*` 便于核对。
3. **录像清单与播放单不落库**：按题面“提交……各录像文件……”的请求语义，
   录像元数据随定位请求传入、播放单无状态返回；`data/demo.db` 中仍是原
   e2e 演示数据。若后续需要留存每次定位的录像清单/播放单/审计历史，需新增
   表与端点（当前不影响任务要求）。
4. **既有校时端点的同站并发更正理论竞态**：`/admin/stations/{name}/offset`
   的“取最新版本 → 追加”在两个同站更正并发时存在 check-then-insert 窗口
   （原有设计，非本次引入，且定位只读路径不依赖写锁）；本次并发实测覆盖的
   是“定位 + 补传 + 单条校时”混合负载。若要严格保证并发校时的版本序，可
   后续加唯一约束/串行化事务。
5. 接口与既有 API 一样**无鉴权**，定位为内网裁判系统场景；如需对外暴露应
   加认证与审计。
