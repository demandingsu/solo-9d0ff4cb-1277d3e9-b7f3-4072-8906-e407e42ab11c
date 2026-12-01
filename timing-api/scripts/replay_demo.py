"""冲线回看定位端到端实测脚本：对运行中的 API 演练全部定位场景。

用法（先启动服务，例如 ``docker compose up --build`` 或本地 uvicorn）::

    python scripts/replay_demo.py
    # 可选：REPLAY_BASE=http://127.0.0.1:8000 python scripts/replay_demo.py

脚本只依赖标准库，会先调用 /admin/setup 重置赛事并造数，然后实测：

1. 两台录像重叠 400ms、校时前终点 T=GUN+5000：返回 2 段最少播放单，
   重叠区只播一次（CAM-A 播到切点 G+6200，CAM-B 从 G+6200 起）；
2. 裁判把**终点站**时差 +1000（已生效），终点卡校正时刻移到 G+6000：
   关键区间 [G+5500, G+6500] 骑过两文件接缝/重叠区，失去单片覆盖
   -> ``key_requires_switch``，不发播放单（题面指定实测情形）；
3. 录像有缺口 -> ``recording_gap`` 并给出缺口区间；
4. 未完赛选手 -> ``not_finished``；
5. 单个长文件覆盖整窗 -> 1 段；
6. 并发：定位请求与补传打卡、时差更正同时提交，全部正常。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("REPLAY_BASE", "http://127.0.0.1:8000")
GUN = 1_700_000_000_000  # 固定发令时刻（毫秒），便于可重复演示

# 两台重叠录像：
#   CAM-A 主钟 [G+0,   G+6200]
#   CAM-B 主钟 [G+5800, G+12000]  重叠 [G+5800, G+6200]（400ms）
OVERLAP_RECS = [
    {"file_id": "CAM-A", "start_ms": GUN, "duration_ms": 6200},
    {"file_id": "CAM-B", "start_ms": GUN + 5800, "duration_ms": 6200},
]
# 终点时差更正的生效时刻（2023 年的固定时刻，相对服务端当前墙钟早已生效；
# 用 ?at_ms=E-1 可复现校时前的旧时差视角）。
CORR_EFFECTIVE = GUN + 6_000


def call(method: str, path: str, payload: dict | None = None, params: dict | None = None):
    url = BASE + path
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def show(title: str, status: int, body: dict) -> None:
    print(f"\n=== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def locate(bib: str = "BIB-REV", before=2000, after=3000, recs=None, at_ms=None):
    payload = {
        "bib": bib,
        "before_ms": before,
        "after_ms": after,
        "recordings": OVERLAP_RECS if recs is None else recs,
    }
    return call("POST", "/replay/locate", payload, params={"at_ms": at_ms} if at_ms else None)


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    # 0. 健康检查
    status, body = call("GET", "/health")
    if status != 200:
        print("服务未就绪，请先启动 API（docker compose up --build 或 uvicorn）", file=sys.stderr)
        return 1
    print("健康检查:", body, "| BASE =", BASE)

    # 1. 重置赛事：cp1 -> finish（末站即终点）
    status, body = call(
        "POST",
        "/admin/setup",
        {
            "gun_ms": GUN,
            "stations": [
                {"name": "cp1", "initial_offset_ms": 0},
                {"name": "finish", "initial_offset_ms": 0},
            ],
        },
    )
    check("1. /admin/setup 初始化", status == 200, str(body))

    # 2. 造数：BIB-REV 的 cp1@G+1000、终点卡本机 G+5000（时差 0 -> 校正 T=G+5000）
    for station, delta in [("cp1", 1_000), ("finish", 5_000)]:
        st, b = call(
            "POST", "/punches",
            {"bib": "BIB-REV", "station": station, "local_ms": GUN + delta},
        )
        check(f"2. 上报 {station} 打卡", st == 201, str(b))

    # 3. 裁判更正终点站时差 0 -> +1000，生效时刻 E=G+6000（对真实墙钟已生效）
    status, body = call(
        "POST",
        "/admin/stations/finish/offset",
        {"station": "finish", "new_offset_ms": 1000, "effective_from_ms": CORR_EFFECTIVE},
    )
    show("3. 终点站时差更正 0 -> +1000（effective_from=G+6000）", status, body)
    check("3. 时差更正受理", status == 200, str(body))
    check("3b. 按真实墙钟该更正已生效（active_offset_ms=1000）",
          body.get("active_offset_ms") == 1000, str(body.get("active_offset_ms")))

    # 4. 校时前视角（at_ms=E-1，旧时差）：重叠录像下应得 2 段最少播放单
    status, before = locate(at_ms=CORR_EFFECTIVE - 1)
    show("4. 校时前定位（at_ms=E-1，T=G+5000；重叠录像 -> 2 段）", status, before)
    check("4a. HTTP 200", status == 200, str(before))
    check("4b. 出播放单 ok=true", before.get("ok") is True, str(before))
    check("4c. 冲线基准 T=G+5000 且终点时差 0",
          before.get("finish", {}).get("corrected_ms") == GUN + 5000
          and before["finish"]["offset_ms"] == 0,
          str(before.get("finish")))
    pl = before.get("playlist") or []
    check("4d. 最少 2 段（无单文件覆盖整窗）", len(pl) == 2, f"segments={len(pl)}")
    if len(pl) == 2:
        check("4e. 段1=CAM-A 片内 [3000,6200]",
              pl[0]["file_id"] == "CAM-A" and pl[0]["in_start_ms"] == 3000
              and pl[0]["in_end_ms"] == 6200, str(pl[0]))
        check("4f. 段2=CAM-B 片内 [400,2200]",
              pl[1]["file_id"] == "CAM-B" and pl[1]["in_start_ms"] == 400
              and pl[1]["in_end_ms"] == 2200, str(pl[1]))
        check("4g. 切点相接且无重叠（主钟 G+6200）",
              pl[0]["master_end_ms"] == pl[1]["master_start_ms"] == GUN + 6200,
              f"{pl[0]['master_end_ms']} vs {pl[1]['master_start_ms']}")
        check("4h. 关键段为 CAM-A 单片覆盖 [G+4500,G+5500]",
              before.get("key_file_id") == "CAM-A", str(before.get("key_file_id")))

    # 5. 【题面指定实测】校时后默认视角（真实当前时刻，新时差生效）：
    #    T 移到 G+6000；K=[G+5500,G+6500]；A 止 G+6200、B 起 G+5800，
    #    没有任一文件完整覆盖 K -> key_requires_switch。
    status, after = locate()
    show("5. 校时后定位（默认当前时刻，T=G+6000；重叠+校时使关键段失去单片覆盖）",
         status, after)
    check("5a. HTTP 200（业务拒绝也是 200 信封）", status == 200, str(after))
    check("5b. ok=false", after.get("ok") is False, str(after))
    check("5c. 原因 key_requires_switch",
          after.get("reason") == "key_requires_switch", str(after.get("reason")))
    check("5d. 不发播放单 playlist=null", after.get("playlist") is None, str(after.get("playlist")))
    check("5e. 终点卡采用新时差 offset=1000、T=G+6000",
          after.get("finish", {}).get("offset_ms") == 1000
          and after["finish"]["corrected_ms"] == GUN + 6000,
          str(after.get("finish")))
    check("5f. 整窗仍连续覆盖（不报 gap）且 gaps 为空",
          after.get("gaps") == [], str(after.get("gaps")))

    # 6. 录像缺口 -> recording_gap
    gap_recs = [
        {"file_id": "CAM-A", "start_ms": GUN, "duration_ms": 4000},      # 到 G+4000
        {"file_id": "CAM-B", "start_ms": GUN + 6000, "duration_ms": 4000},  # 从 G+6000
    ]
    status, gap_body = locate(recs=gap_recs)
    show("6. 录像有缺口（G+4000..G+6000 无覆盖）", status, gap_body)
    check("6a. reason=recording_gap", gap_body.get("reason") == "recording_gap",
          str(gap_body.get("reason")))
    check("6b. 缺口区间回报正确",
          gap_body.get("gaps") == [{"start_ms": GUN + 4000, "end_ms": GUN + 6000}],
          str(gap_body.get("gaps")))
    check("6c. 不发播放单", gap_body.get("playlist") is None, "")

    # 7. 未完赛选手 -> not_finished
    st, _ = call("POST", "/punches",
                 {"bib": "BIB-DNF", "station": "cp1", "local_ms": GUN + 1000})
    check("7. BIB-DNF 仅报 cp1", st == 201)
    status, dnf_body = locate(bib="BIB-DNF", recs=[{"file_id": "A", "start_ms": GUN, "duration_ms": 20000}])
    show("7. 未完赛选手 BIB-DNF", status, dnf_body)
    check("7a. reason=not_finished", dnf_body.get("reason") == "not_finished",
          str(dnf_body.get("reason")))
    check("7b. 缺失 finish 站", dnf_body.get("missing_stations") == ["finish"],
          str(dnf_body.get("missing_stations")))
    check("7c. 不发播放单", dnf_body.get("playlist") is None, "")

    # 8. 单文件覆盖整窗 -> 1 段，片内起止精确
    one_rec = [{"file_id": "CAM-ONLY", "start_ms": GUN, "duration_ms": 20_000}]
    status, one = locate(before=500, after=500, recs=one_rec)
    show("8. 单文件覆盖 [T-500,T+500]（T=G+6000 -> 片内 5500..6500）", status, one)
    check("8a. ok 且 1 段", one.get("ok") is True and one.get("segment_count") == 1, str(one))
    if one.get("playlist"):
        seg = one["playlist"][0]
        check("8b. 片内起止 [5500,6500]",
              seg["file_id"] == "CAM-ONLY" and seg["in_start_ms"] == 5500
              and seg["in_end_ms"] == 6500, str(seg))

    # 9. 并发：定位生成期间，补传打卡与校时照常提交
    conc_errors: list[str] = []
    barrier = threading.Barrier(13)

    def worker(i: int) -> int:
        barrier.wait()
        try:
            if i % 2 == 0:
                st, b = call("POST", "/punches", {
                    "bib": f"BIB-CONC-{i % 6}", "station": "cp1",
                    "local_ms": GUN + 2000 + i,
                })
                if st not in (201, 200):
                    conc_errors.append(f"punch#{i} HTTP {st}: {b}")
                return st
            st, b = locate(before=500, after=500,
                            recs=[{"file_id": "CAM-ONLY", "start_ms": GUN, "duration_ms": 20000}])
            if st != 200 or not b.get("ok"):
                conc_errors.append(f"locate#{i} HTTP {st}: {b}")
            return st
        except Exception as e:  # noqa: BLE001
            conc_errors.append(f"worker#{i} exception: {e!r}")
            return 0

    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(worker, i) for i in range(12)]
        # 主线程同时提交一笔 cp1 时差更正（默认当前时刻生效；cp1 此前只有初始版本）
        barrier.wait()
        st_off, off_body = call(
            "POST", "/admin/stations/cp1/offset",
            {"station": "cp1", "new_offset_ms": 50},
        )
        check("9a. 并发期间校时提交成功", st_off == 200, f"HTTP {st_off}: {off_body}")
        statuses = [f.result(timeout=30) for f in futs]
    check("9b. 12 个并发补传/定位请求全部成功",
          all(s in (200, 201) for s in statuses) and not conc_errors,
          "; ".join(conc_errors) or f"statuses={statuses}")

    st, raw = call("GET", "/punches/BIB-CONC-0")
    check("9c. 并发补传的打卡已入库（BIB-CONC-0 至少 1 笔）",
          st == 200 and len(raw.get("punches", [])) >= 1, str(raw)[:200])
    st, race = call("GET", "/race")
    cp1 = next((s for s in race.get("stations", []) if s["name"] == "cp1"), {})
    check("9d. 并发校时已生效（cp1 active_offset_ms=50）",
          cp1.get("active_offset_ms") == 50, str(cp1.get("active_offset_ms")))

    print("\n" + "=" * 60)
    if failures:
        print(f"实测完成，但有 {len(failures)} 项断言失败: {failures}")
        return 2
    print("全部实测断言通过 ✔  回看定位场景（含重叠录像+校时致关键段单片覆盖丢失）已验证。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
