# 步行赛计时 API（FastAPI + SQLite）

各计时站按 **选手号 + 本机毫秒时刻** 报打卡，服务端用本站时差把本机时刻
校正为主钟时刻，按必经站序自动重判最早完赛成绩。支持乱序补传、同站多刷、
裁判对单站时差定时更正（生效前后分别按旧时差/新时差判罚）。

## 判罚规则

- 校正时刻 `corrected_ms = local_ms + 本站生效时差 offset_ms`，全部为 Unix 毫秒整数。
- 从发令时刻起按站序（1 → N，末站即终点）各取一笔：
  - 第 1 站取校正时刻 **≥ 发令** 的最早一笔（发令前打卡弃用）；
  - 其后每站取校正时刻 **严格大于** 上一站所选时刻的最早一笔（相等不算）。
- 贪心取法使末站时刻最小，即返回 **最早完赛用时** = 末站校正时刻 − 发令时刻。
- 任一站凑不齐 → `dnf`，并列出缺失站；同时返回该选手全部原始打卡数。
- 原始打卡只追加、永不修改，同站多刷全部保留，重判时随时可重新选用。

## 时差更正语义

- 每站时差保留完整版本历史：`POST /admin/stations/{name}/offset` 追加新版本
  （`effective_from_ms` 缺省为当前时刻，也可指定未来时刻）。
- 查询时刻 `at_ms` 下，生效的是 `effective_from_ms <= at_ms` 的最新版本。
- **生效前**：照常收打卡，成绩按旧时差计算；**生效后**：以新时差对全部历史
  打卡（含待生效期间收下的）重判。
- 所有查询端点支持 `?at_ms=` 模拟任意时刻，便于裁判复核与演示。

## 接口一览（Swagger 演示在 `/docs`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/admin/setup` | 初始化赛事：发令时刻 + 必经站序（末站为终点），重置旧数据 |
| POST | `/admin/stations/{station}/offset` | 裁判更正一站时差，可定时生效 |
| GET | `/race` | 赛事信息、站序、各站当前时差与版本历史 |
| POST | `/punches` | 上报单笔打卡（乱序补传、同站多刷均可） |
| POST | `/punches/batch` | 批量补传打卡 |
| GET | `/results/{bib}` | 单选手成绩：最早完赛用时 + 所用打卡 / DNF |
| GET | `/results` | 全部有打卡选手的成绩一览 |
| GET | `/punches/{bib}` | 选手全部原始打卡及当前校正时刻（审计） |
| POST | `/replay/locate` | **冲线回看定位**：返回片段数最少的播放单（兼容别名 `/replay`、`/replay/position`、`/api/replay/locate`、`/api/replay`） |
| GET | `/health` | 健康检查 |

## 冲线回看定位 `POST /replay/locate`

裁判复看选手冲线画面时调用。请求体提交选手号、冲线前后要看的毫秒数
（**各至少 500**），以及本次可用的全部录像文件（编号、主钟起点、时长）：

```json
{
  "bib": "BIB-REV",
  "before_ms": 2000,
  "after_ms": 3000,
  "recordings": [
    { "file_id": "CAM-A", "start_ms": 1700000000000, "duration_ms": 6200 },
    { "file_id": "CAM-B", "start_ms": 1700000005800, "duration_ms": 6200 }
  ]
}
```

- **冲线基准 T**：不重新判罚，直接取现有完赛判定（`judge_bib`）选中的
  **终点卡**（站序最大的末站所用打卡）的校正时刻 `corrected_ms`；响应里的
  `finish` 字段回显该卡的 `punch_id / station / local_ms / offset_ms / corrected_ms`。
- **回看窗** `W = [T - before_ms, T + after_ms]`；**关键区间**
  `K = [T - 500, T + 500]`（冲线前后各 500ms）。
- **硬性条件**：
  1. `W` 必须被录像区间 `[start_ms, start_ms + duration_ms]` 的并集连续覆盖
     （端点相接算连续）；
  2. `K` 必须被**同一个文件**完整覆盖——关键 1000ms 内不得换片；
  3. 播放单各段首尾相接、主钟区间互不重叠，任意主钟时刻至多出现一次
     （重叠录像只在切点之后交给下一段，重叠区不会重复播放）；
  4. 在满足以上条件的播放单中，返回**片段数最少**的方案。规划器枚举所有能
     覆盖 K 的候选关键文件，关键段在该文件内取最大延伸，两侧用最少段贪心
     铺段（随机实例已与暴力 DP 最优解对拍 600 例，见 `tests/test_replay.py`）。
- **成功响应** `ok=true`：`playlist` 按播放顺序给出每段
  `{seq, file_id, in_start_ms, in_end_ms, master_start_ms, master_end_ms}`，
  其中 `in_start_ms/in_end_ms` 是**片内起止毫秒**（相对该文件主钟起点），
  `master_*` 为对应主钟坐标（审计用）；`key_file_id` 是覆盖关键区间的文件。
- **业务拒绝**（HTTP 200 信封，`ok=false`、`playlist=null`，不发播放单）：

  | `reason` | 含义 | 附带信息 |
  | --- | --- | --- |
  | `not_finished` | 现有完赛判定为 DNF，没有选中的终点卡 | `missing_stations`、`stored_punches` |
  | `recording_gap` | 回看窗内录像有缺口，整窗不能连续覆盖 | `gaps: [{start_ms, end_ms}]` |
  | `key_requires_switch` | 整窗能覆盖，但没有单个文件覆盖 K，关键画面必须换片 | `window.key_start_ms/key_end_ms` |

  请求字段非法（前后毫秒 < 500、文件编号重复、时长 ≤ 0、缺字段等）返回
  FastAPI 422；赛事未初始化返回 409。
- **快照语义**：端点在任何取数之前记录 `as_of_ms`（可用 `?at_ms=` 模拟），
  本次定位只以该时刻**已入库的打卡**和**当时生效的时差版本**判定终点卡；
  定位是无状态纯计算 + 单次只读判罚，不加锁、不阻塞写入，生成期间
  `POST /punches`、`POST /punches/batch` 与 `POST /admin/stations/.../offset`
  照常提交（`scripts/replay_demo.py` 第 9 节有并发实测）。

### 从 `/docs` 演示定位（Docker Compose 启动后）

1. `docker compose up --build`，打开 http://localhost:8000/docs ；
2. 调 `POST /admin/setup`，body 用
   `{"gun_ms": 1700000000000, "stations": [{"name":"cp1","initial_offset_ms":0},{"name":"finish","initial_offset_ms":0}]}`；
3. 调两次 `POST /punches` 造冲线卡：
   - `{"bib":"BIB-REV","station":"cp1","local_ms":1700000001000}`
   - `{"bib":"BIB-REV","station":"finish","local_ms":1700000005000}`
4. 调 `POST /replay/locate`，直接选用 Swagger 里的
   `overlap-min-playlist` 示例（或上面的 JSON）：此时 T=1700000005000，
   返回 2 段播放单 `CAM-A 片内 [3000,6200]` → `CAM-B 片内 [400,2200]`；
5. 再调 `POST /admin/stations/finish/offset`：
   `{"station":"finish","new_offset_ms":1000,"effective_from_ms":1700000006000}`
   （该时刻相对当前墙钟早已生效），然后**不带 `at_ms`** 再次定位：
   终点卡校正时刻移到 `1700000006000`，关键区间
   `[1700000005500,1700000006500]` 骑过两台重叠录像的接缝，返回
   `key_requires_switch`、`playlist=null`——即“重叠录像 + 校时使关键段
   失去单片覆盖”的实测情形。

也可以一条命令跑完整实测（仅标准库）：

```bash
python scripts/replay_demo.py          # 默认打 http://127.0.0.1:8000
REPLAY_BASE=http://localhost:8000 python scripts/replay_demo.py
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs  交互演示
```

SQLite 数据库存放在命名卷 `timing-data` 挂载的 `/data/timing.db`，
容器重启数据不丢；已开启 WAL、外键与 busy_timeout。

## 本地直接运行（无 Docker 时）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
TIMING_DB_PATH=./data/timing.db uvicorn app.main:app --reload --port 8000
```

## 测试与端到端实测

```bash
pytest -q                      # 30 个测试（10 个计时规则 + 20 个回看定位/对拍），独立临时库
python scripts/e2e_demo.py     # 对 :8000 运行中的服务做完整计时场景实测
python scripts/replay_demo.py  # 对 :8000 运行中的服务做回看定位全场景实测（含重叠+校时关键段失效、并发）
```

`scripts/e2e_demo.py` 演练：乱序补传 → 同站多刷取最早链 → 未来生效的时差更正
→ 生效前旧时差查成绩 → 待生效期间继续收打卡 → 生效后新时差重判 → DNF → 原始审计。

`scripts/replay_demo.py` 演练：重叠录像的最少段播放单（重叠区只播一次）→
终点时差 +1000 使冲线 T 跨过录像接缝、关键 1000ms 失去单片覆盖
（`key_requires_switch`）→ 录像缺口（`recording_gap`）→ 未完赛（`not_finished`）
→ 单文件 1 段 → 定位并发期间补传打卡与校时照常提交。

## 目录结构

```
app/            FastAPI 应用（db 持久层 / services 判罚引擎 / replay 回看规划引擎 / main 路由 / schemas）
tests/          pytest 规则测试与回看定位测试（含暴力 DP 最优解对拍）
scripts/        端到端实测脚本（仅标准库）：e2e_demo.py（计时）、replay_demo.py（回看定位）
Dockerfile, docker-compose.yml, requirements.txt
```
