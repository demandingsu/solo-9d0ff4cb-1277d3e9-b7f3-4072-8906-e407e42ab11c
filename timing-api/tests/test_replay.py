"""回看定位 API 与规划引擎测试。

覆盖：
- 请求校验（前后毫秒各 >=500、文件编号唯一、时长为正）；
- 未完赛 / 录像缺口 / 关键画面必须换片三类拒绝；
- 最少片段播放单、重叠录像去重播放、切点无重叠；
- 时差更正使终点卡移动、关键段失去单片覆盖（题面要求的实测情形）；
- 快照时刻 ``?at_ms=`` 与别名路由；
- 随机小实例上与暴力 DP 最优解对拍。
"""

from __future__ import annotations

import random
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import replay
from tests.conftest import GUN, setup_race


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _rec(file_id, start, duration):
    return {"file_id": file_id, "start_ms": start, "duration_ms": duration}


def _locate(client, bib="BIB-REV", before=2000, after=3000, recordings=None, at_ms=None):
    body = {
        "bib": bib,
        "before_ms": before,
        "after_ms": after,
        "recordings": recordings
        if recordings is not None
        else [_rec("CAM-A", GUN, 6200), _rec("CAM-B", GUN + 5800, 6200)],
    }
    params = {"at_ms": at_ms} if at_ms is not None else None
    return client.post("/replay/locate", json=body, params=params)


def _seed_replay_race(client, gun=GUN, finish_local_delta=5000, finish_offset=0):
    """建 cp1 + finish 两站，cp1@+1000、finish@+finish_local_delta。"""
    setup_race(
        client,
        gun=gun,
        stations=[
            {"name": "cp1", "initial_offset_ms": 0},
            {"name": "finish", "initial_offset_ms": finish_offset},
        ],
    )
    r = client.post(
        "/punches",
        json={"bib": "BIB-REV", "station": "cp1", "local_ms": gun + 1000},
    )
    assert r.status_code == 201, r.text
    r = client.post(
        "/punches",
        json={"bib": "BIB-REV", "station": "finish", "local_ms": gun + finish_local_delta},
    )
    assert r.status_code == 201, r.text


def _assert_partition_invariants(body, left, right, key_left, key_right):
    """对成功播放单做独立不变量校验。"""
    assert body["ok"] is True
    segs = body["playlist"]
    assert len(segs) == body["segment_count"] >= 1
    assert segs[0]["master_start_ms"] == left
    assert segs[-1]["master_end_ms"] == right
    covered = []
    for i, s in enumerate(segs):
        assert s["in_end_ms"] > s["in_start_ms"]
        assert s["master_end_ms"] > s["master_start_ms"]
        # 片内偏移与主钟坐标一致（主钟起点由请求给定，这里用响应无法反推文件起点，
        # 故只校验偏移差 == 主钟段长）
        assert s["in_end_ms"] - s["in_start_ms"] == s["master_end_ms"] - s["master_start_ms"]
        if i > 0:
            prev = segs[i - 1]
            assert s["master_start_ms"] == prev["master_end_ms"], "相邻段必须切点相接"
            assert s["master_start_ms"] >= prev["master_end_ms"], "主钟区间不得重叠"
        covered.append((s["master_start_ms"], s["master_end_ms"], s["file_id"]))
    # 关键区间必须完整落在某一段内（同一文件）
    key_hits = [
        s
        for s in segs
        if s["master_start_ms"] <= key_left and s["master_end_ms"] >= key_right
    ]
    assert len(key_hits) == 1, f"关键区间必须由恰好一段完整覆盖: {key_hits}"
    assert key_hits[0]["file_id"] == body["key_file_id"]


# ---------------------------------------------------------------------------
# 请求校验与路由
# ---------------------------------------------------------------------------


def test_replay_requires_race_initialized(client):
    r = _locate(client)
    assert r.status_code == 409
    assert "setup" in r.json()["detail"]


@pytest.mark.parametrize(
    "patch",
    [
        {"before_ms": 499},
        {"after_ms": 499},
        {"before_ms": 0},
        {"after_ms": -10},
    ],
)
def test_replay_margins_must_be_at_least_500(client, patch):
    _seed_replay_race(client)
    body = {
        "bib": "BIB-REV",
        "before_ms": 2000,
        "after_ms": 3000,
        "recordings": [_rec("A", GUN, 10000)],
    }
    body.update(patch)
    r = client.post("/replay/locate", json=body)
    assert r.status_code == 422


def test_replay_recordings_validation(client):
    _seed_replay_race(client)
    base = {"bib": "BIB-REV", "before_ms": 500, "after_ms": 500}

    r = client.post("/replay/locate", json={**base, "recordings": []})
    assert r.status_code == 422

    r = client.post(
        "/replay/locate",
        json={**base, "recordings": [_rec("A", GUN, 0)]},
    )
    assert r.status_code == 422  # duration > 0

    r = client.post(
        "/replay/locate",
        json={
            **base,
            "recordings": [_rec("DUP", GUN, 100), _rec("DUP", GUN + 10, 100)],
        },
    )
    assert r.status_code == 422
    assert "唯一" in r.json()["detail"][0]["msg"] or "unique" in r.json()["detail"][0]["msg"]

    r = client.post(
        "/replay/locate",
        json={"before_ms": 500, "after_ms": 500, "recordings": [_rec("A", GUN, 100)]},
    )
    assert r.status_code == 422  # 缺 bib


def test_replay_alias_routes_and_openapi(client):
    _seed_replay_race(client)
    body = {"bib": "BIB-REV", "before_ms": 500, "after_ms": 500,
            "recordings": [_rec("CAM-ONLY", GUN, 20000)]}
    for path in (
        "/replay/locate",
        "/replay",
        "/api/replay/locate",
        "/replay/position",
        "/api/replay",
    ):
        r = client.post(path, json=body)
        assert r.status_code == 200, (path, r.text)
        assert r.json()["ok"] is True

    spec = client.get("/openapi.json").json()
    assert "/replay/locate" in spec["paths"]
    assert "回看定位" in spec["paths"]["/replay/locate"]["post"]["tags"]


# ---------------------------------------------------------------------------
# 三类业务拒绝
# ---------------------------------------------------------------------------


def test_replay_dnf_returns_reason_without_playlist(client):
    setup_race(client)  # 默认三站 cp1/cp2/finish
    _punch = lambda station, delta: client.post(
        "/punches",
        json={"bib": "BIB-DNF", "station": station, "local_ms": GUN + delta},
    )
    _punch("cp1", 1000)

    r = _locate(client, bib="BIB-DNF", recordings=[_rec("A", GUN, 20000)])
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["reason"] == "not_finished"
    assert body["playlist"] is None
    assert body["finish"] is None
    assert body["window"] is None
    assert body["missing_stations"] == ["cp2", "finish"]
    assert "未完赛" in body["message"]
    # 没有任何打卡的选手同样是 not_finished（而非 404）
    r2 = _locate(client, bib="NOBODY", recordings=[_rec("A", GUN, 20000)])
    assert r2.status_code == 200 and r2.json()["reason"] == "not_finished"


def test_replay_gap_returns_gap_intervals(client):
    _seed_replay_race(client)  # T = GUN + 5000
    # 窗 [G+3000, G+8000]；A 只到 G+4000，B 从 G+6000 开始 -> 缺口 (G+4000,G+6000)
    recs = [_rec("CAM-A", GUN, 4000), _rec("CAM-B", GUN + 6000, 4000)]
    r = _locate(client, before=2000, after=3000, recordings=recs)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["reason"] == "recording_gap"
    assert body["playlist"] is None
    assert body["finish"]["corrected_ms"] == GUN + 5000
    assert body["gaps"] == [{"start_ms": GUN + 4000, "end_ms": GUN + 6000}]
    assert "缺口" in body["message"]


def test_replay_key_requires_switch_at_file_seam(client):
    _seed_replay_race(client)  # T = GUN + 5000
    # 先把终点卡校到 G+6000（用时差），使关键区间 [G+5500,G+6500] 骑在两文件接缝上
    r = client.post(
        "/admin/stations/finish/offset",
        json={"station": "finish", "new_offset_ms": 1000, "effective_from_ms": GUN},
    )
    assert r.status_code == 200
    # 接缝在 G+6000：A=[G,G+6000]，B=[G+6000,G+12000]，整窗可连续覆盖
    recs = [_rec("CAM-A", GUN, 6000), _rec("CAM-B", GUN + 6000, 6000)]
    r = _locate(client, before=2000, after=3000, recordings=recs)
    body = r.json()
    assert body["ok"] is False
    assert body["reason"] == "key_requires_switch"
    assert body["playlist"] is None
    assert body["window"]["key_start_ms"] == GUN + 5500
    assert body["window"]["key_end_ms"] == GUN + 6500
    assert "关键" in body["message"] and "换片" in body["message"]


# ---------------------------------------------------------------------------
# 成功播放单：最少段 + 重叠处理
# ---------------------------------------------------------------------------


def test_replay_single_file_one_segment_exact_offsets(client):
    _seed_replay_race(client)  # T = G+5000
    recs = [_rec("CAM-ONLY", GUN, 20000)]
    r = _locate(client, before=500, after=500, recordings=recs)
    body = r.json()
    assert r.status_code == 200, body
    assert body["ok"] is True
    assert body["segment_count"] == 1
    seg = body["playlist"][0]
    assert seg == {
        "seq": 1,
        "file_id": "CAM-ONLY",
        "in_start_ms": 4500,
        "in_end_ms": 5500,
        "master_start_ms": GUN + 4500,
        "master_end_ms": GUN + 5500,
    }
    assert body["key_file_id"] == "CAM-ONLY"
    assert body["finish"]["punch_id"] >= 1
    assert body["finish"]["station"] == "finish"
    assert body["finish"]["corrected_ms"] == GUN + 5000
    _assert_partition_invariants(
        body, GUN + 4500, GUN + 5500, GUN + 4500, GUN + 5500
    )


def test_replay_overlapping_files_min_segments_no_double_play(client):
    """题面核心情形：两台录像重叠 400ms，旧校时下关键段在 CAM-A 单片内。"""
    _seed_replay_race(client)  # T = G+5000, finish offset 0
    recs = [
        _rec("CAM-A", GUN, 6200),        # [G, G+6200]
        _rec("CAM-B", GUN + 5800, 6200),  # [G+5800, G+12000] 重叠 [5800,6200]
    ]
    r = _locate(client, before=2000, after=3000, recordings=recs)
    body = r.json()
    assert r.status_code == 200, body
    assert body["ok"] is True, body
    # 没有任何单文件覆盖整窗 [G+3000, G+8000]（A 止 6200，B 起 5800>3000）
    assert body["segment_count"] == 2
    assert [s["file_id"] for s in body["playlist"]] == ["CAM-A", "CAM-B"]
    assert body["playlist"][0]["in_start_ms"] == 3000
    assert body["playlist"][0]["in_end_ms"] == 6200
    assert body["playlist"][1]["in_start_ms"] == 400   # 6200 - 5800
    assert body["playlist"][1]["in_end_ms"] == 2200   # 8000 - 5800
    # 重叠区 [G+5800,G+6200] 只由 CAM-A 播放，CAM-B 从切点 G+6200 开始
    master_ranges = [
        (s["master_start_ms"], s["master_end_ms"]) for s in body["playlist"]
    ]
    assert master_ranges == [(GUN + 3000, GUN + 6200), (GUN + 6200, GUN + 8000)]
    _assert_partition_invariants(
        body, GUN + 3000, GUN + 8000, GUN + 4500, GUN + 5500
    )


def test_replay_constrained_optimum_three_segments_when_greedy_cuts_key(client):
    """朴素贪心会在关键区间内切两片；带单片关键约束的最优单为 3 段。"""
    _seed_replay_race(client)  # T = G+5000
    # A=[G,G+5000]、B=[G+5000,G+10000] 在 T 处接缝；C=[G+4400,G+5600] 独盖关键 K
    recs = [
        _rec("CAM-A", GUN, 5000),
        _rec("CAM-B", GUN + 5000, 5000),
        _rec("CAM-C", GUN + 4400, 1200),
    ]
    r = _locate(client, before=5000, after=5000, recordings=recs)
    body = r.json()
    assert body["ok"] is True, body
    assert body["segment_count"] == 3
    assert body["key_file_id"] == "CAM-C"
    assert [s["file_id"] for s in body["playlist"]] == ["CAM-A", "CAM-C", "CAM-B"]
    key_seg = body["playlist"][1]
    assert key_seg["file_id"] == "CAM-C"
    assert key_seg["in_start_ms"] == 0       # G+4400 - G+4400
    assert key_seg["in_end_ms"] == 1200      # G+5600 - G+4400
    _assert_partition_invariants(
        body, GUN, GUN + 10000, GUN + 4500, GUN + 5500
    )


def test_replay_does_not_mutate_punches(client):
    _seed_replay_race(client)
    before = client.get("/punches/BIB-REV").json()["punches"]
    assert len(before) == 2
    _locate(client, recordings=[_rec("A", GUN, 20000)])
    after = client.get("/punches/BIB-REV").json()["punches"]
    assert [p["punch_id"] for p in after] == [p["punch_id"] for p in before]


# ---------------------------------------------------------------------------
# 快照语义：取数时刻 + 生效时差
# ---------------------------------------------------------------------------


def test_replay_snapshot_at_ms_uses_offset_in_effect(client):
    """同一请求在时差生效前后用 ?at_ms= 得到不同冲线时刻与结论。"""
    _seed_replay_race(client)  # finish offset 初始 0，T=G+5000
    t0 = GUN + 6000
    r = client.post(
        "/admin/stations/finish/offset",
        json={"station": "finish", "new_offset_ms": 1000, "effective_from_ms": t0},
    )
    assert r.status_code == 200
    recs = [_rec("CAM-A", GUN, 6200), _rec("CAM-B", GUN + 5800, 6200)]

    before = _locate(client, before=2000, after=3000, recordings=recs, at_ms=t0 - 1).json()
    assert before["as_of_ms"] == t0 - 1
    assert before["finish"]["offset_ms"] == 0
    assert before["finish"]["corrected_ms"] == GUN + 5000
    assert before["ok"] is True and before["segment_count"] == 2

    after = _locate(client, before=2000, after=3000, recordings=recs, at_ms=t0).json()
    assert after["as_of_ms"] == t0
    assert after["finish"]["offset_ms"] == 1000
    assert after["finish"]["corrected_ms"] == GUN + 6000
    assert after["ok"] is False
    assert after["reason"] == "key_requires_switch"


def test_replay_real_time_correction_breaks_key_single_file(client):
    """题面要求的实测情形（HTTP 全链路、真实墙钟）：

    重叠录像 [G,G+6200] / [G+5800,G+12000]；终点时差更正 +1000 已生效，
    终点卡校正时刻由 G+5000 移到 G+6000，关键区间 [G+5500,G+6500] 不再被
    任一文件单片覆盖 -> key_requires_switch，不发播放单。
    """
    _seed_replay_race(client)
    r = client.post(
        "/admin/stations/finish/offset",
        json={"station": "finish", "new_offset_ms": 1000, "effective_from_ms": GUN},
    )
    assert r.status_code == 200
    assert r.json()["active_offset_ms"] == 1000  # GUN 是 2023 年时刻，相对当前早已生效

    recs = [
        _rec("CAM-A", GUN, 6200),
        _rec("CAM-B", GUN + 5800, 6200),
    ]
    body = _locate(client, before=2000, after=3000, recordings=recs).json()
    assert body["ok"] is False
    assert body["reason"] == "key_requires_switch"
    assert body["playlist"] is None
    assert body["finish"]["offset_ms"] == 1000
    assert body["finish"]["corrected_ms"] == GUN + 6000
    assert body["window"]["start_ms"] == GUN + 4000
    assert body["window"]["end_ms"] == GUN + 9000
    # 整窗本身仍连续覆盖（缺口检查先于关键检查，这里不应报 gap）
    assert body["gaps"] == []


def test_replay_concurrent_writes_and_locates(client):
    """定位生成期间，补传打卡照常提交：并发混合请求全部成功。"""
    _seed_replay_race(client)
    recs = [_rec("CAM-A", GUN, 20000)]

    def work(i: int):
        if i % 2 == 0:
            r = client.post(
                "/punches",
                json={"bib": f"BIB-C{i % 4}", "station": "cp1", "local_ms": GUN + 1000 + i},
            )
            return r.status_code
        r = _locate(client, bib="BIB-REV", before=500, after=500, recordings=recs)
        return r.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(work, range(24)))
    assert all(s in (200, 201) for s in statuses), statuses
    # 并发补传的打卡全部入库
    raw = client.get("/punches/BIB-C0").json()
    assert len(raw["punches"]) >= 1


# ---------------------------------------------------------------------------
# 规划引擎单元测试 + 暴力最优解对拍
# ---------------------------------------------------------------------------


def test_planner_exact_boundary_touch_is_continuous():
    # 两文件在 T=1000 处端点相接：整窗连续，但 K=[500,1500] 跨接缝 -> 无单片
    files = [replay.Recording("A", 0, 1000), replay.Recording("B", 1000, 1000)]
    plan = replay.plan_window(files, finish_ms=1000, before_ms=500, after_ms=500)
    assert plan.ok is False
    assert plan.reason == replay.REASON_KEY_REQUIRES_SWITCH

    # B 前移到 499 起点、时长 1002（止点 1501），与 A 重叠且单片覆盖 K
    files2 = [replay.Recording("A", 0, 1000), replay.Recording("B", 499, 1002)]
    plan2 = replay.plan_window(files2, finish_ms=1000, before_ms=500, after_ms=500)
    assert plan2.ok is True
    assert len(plan2.segments) == 1
    seg = plan2.segments[0]
    assert seg.file_id == "B"
    # 关键段在 B 内尽量延伸：a=max(L=500, s_B=499)=500，b=min(R=1500, e_B=1501)=1500
    assert seg.master_start_ms == 500
    assert seg.master_end_ms == 1500
    assert seg.in_start_ms == 1      # 500 - 499
    assert seg.in_end_ms == 1001     # 1500 - 499


def _brute_force_optimum(files, left, right, k0, k1):
    """离散整数坐标上的精确最优：枚举关键段 + 两侧无约束 DP。

    返回 (状态, 最少段数)：状态为 'gap' / 'key_switch' / 'ok'。
    """
    inf = 10**9

    def min_tile(a: int, b: int) -> int:
        if a > b:
            return 0
        dp = {a: 0}
        for x in range(a, b + 1):
            if x not in dp:
                continue
            for f in files:
                for y in range(x + 1, b + 1):
                    if f.start_ms <= x and y <= f.end_ms:
                        dp[y] = min(dp.get(y, inf), dp[x] + 1)
        return dp.get(b, inf)

    if min_tile(left, right) == inf:
        return "gap", None

    best = inf
    for f in files:
        # 枚举该文件上承载关键区间的段 [p, q]
        for p in range(left, k0 + 1):
            for q in range(k1, right + 1):
                if p < q and f.start_ms <= p and q <= f.end_ms:
                    cost = min_tile(left, p) + 1 + min_tile(q, right)
                    best = min(best, cost)
    if best == inf:
        return "key_switch", None
    return "ok", best


def test_planner_matches_brute_force_random_instances():
    rng = random.Random(20261201)
    for case in range(600):
        n = rng.randint(1, 5)
        files = []
        for i in range(n):
            start = rng.randint(-4, 12)
            dur = rng.randint(1, 14)
            files.append(replay.Recording(f"F{i}", start, dur))
        t = rng.randint(6, 18)
        kh = 2
        before = rng.randint(kh, 8)
        after = rng.randint(kh, 8)
        left, right = t - before, t + after
        k0, k1 = t - kh, t + kh

        plan = replay.plan_window(files, t, before, after, key_half_ms=kh)
        state, optimum = _brute_force_optimum(files, left, right, k0, k1)

        if state == "gap":
            assert plan.ok is False, (case, plan)
            assert plan.reason == replay.REASON_RECORDING_GAP, case
            assert plan.gaps
        elif state == "key_switch":
            assert plan.ok is False, (case, plan)
            assert plan.reason == replay.REASON_KEY_REQUIRES_SWITCH, case
        else:
            assert plan.ok is True, (case, plan.message)
            assert len(plan.segments) == optimum, (
                f"case {case}: planner={len(plan.segments)} brute={optimum} "
                f"files={[(f.file_id, f.start_ms, f.duration_ms) for f in files]} "
                f"T={t} b/a={before}/{after}"
            )
            problems = replay.verify_partition(plan.segments, left, right, k0, k1)
            assert problems == [], (case, problems)


def test_planner_deterministic_tie_break():
    """同段数多解时按请求顺序稳定选择，不依赖 dict/集合迭代。"""
    files = [
        replay.Recording("FIRST", 0, 100),
        replay.Recording("SECOND", 0, 100),
    ]
    p1 = replay.plan_window(files, 50, 50, 50, key_half_ms=50)
    p2 = replay.plan_window(list(reversed(files)), 50, 50, 50, key_half_ms=50)
    assert p1.ok and len(p1.segments) == 1
    assert p1.segments[0].file_id == "FIRST"
    assert p2.segments[0].file_id == "SECOND"
