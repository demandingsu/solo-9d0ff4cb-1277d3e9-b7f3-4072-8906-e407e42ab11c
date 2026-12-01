"""冲线回看定位：在给定录像文件清单上规划**片段数最少**的播放单。

时间约定
--------
所有时刻均为 Unix 毫秒整数。录像文件 ``i`` 由主钟起点 ``s_i`` 与时长
``d_i`` 给出，其覆盖的主钟区间为闭区间 ``[s_i, s_i + d_i]``；端点相接
（如前段止点 == 后段起点）视为连续覆盖，切点是换片边界。

定位基准
--------
``T`` 取现有完赛判定（:func:`app.services.judge_bib`）选中的终点卡校正
时刻（末站所用打卡的 ``corrected_ms``）。回看窗与关键画面为::

    W = [T - before_ms, T + after_ms]      # before_ms, after_ms >= 500
    K = [T - 500, T + 500]                # 冲线前后各 500ms

硬性条件
--------
1. W 必须被所有录像区间的并集**连续覆盖**（无缺口）；
2. K 必须被**同一个文件**完整覆盖（冲线前后各 500ms 不得换片）；
3. 播放单各段首尾相接、互不重叠：任意主钟时刻至多属于一段，同一时刻只播一次；
4. 在满足 1、2 的播放单中，片段数最少。

任一条件不满足时返回结构化原因（``reason``）且不产出播放单：

- ``not_finished``：选手在现有完赛判定下为 DNF，没有选中的终点卡；
- ``recording_gap``：W 内存在录像覆盖缺口；
- ``key_requires_switch``：W 虽可连续覆盖，但没有任何单个文件覆盖 K，
  关键画面处必须换片。

最优性思路
----------
对每个能覆盖 K 的候选关键文件 ``f``，把关键段在 ``f`` 内尽量向两侧延伸到
``a = max(L, s_f)``、``b = min(R, e_f)``（仍包含 K），左右两侧分别用经典
贪心（当前游标处选覆盖游标且终点最远的文件）求最少分段；枚举全部候选关键
文件取总段数最小者。固定关键文件时，关键段越长只会让两侧待铺区间越短，
故最大延伸最优；贪心区间覆盖对单侧分区给出最少段数，因此枚举结果即全局最优。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 选手未完赛（现有完赛判定为 DNF），无终点卡校正时刻可用。
REASON_NOT_FINISHED = "not_finished"
#: 回看窗内录像覆盖存在缺口，整窗无法连续播放。
REASON_RECORDING_GAP = "recording_gap"
#: 整窗可覆盖，但冲线前后各 500ms 的关键区间没有单个文件能完整覆盖。
REASON_KEY_REQUIRES_SWITCH = "key_requires_switch"

KEY_HALF_MS = 500


@dataclass(frozen=True)
class Recording:
    """一个录像文件的定位元数据（由定位请求提交，不落库）。"""

    file_id: str
    start_ms: int
    duration_ms: int

    @property
    def end_ms(self) -> int:
        """文件最后一个主钟时刻（起点 + 时长）。"""
        return self.start_ms + self.duration_ms


@dataclass(frozen=True)
class Segment:
    """播放单中的一段：引用一个文件及其片内起止毫秒。"""

    file_id: str
    in_start_ms: int
    in_end_ms: int
    master_start_ms: int
    master_end_ms: int


@dataclass
class ReplayPlan:
    """定位结果。``ok=False`` 时 ``segments`` 为空、``reason`` 给出原因。"""

    ok: bool
    reason: str | None
    message: str
    segments: list[Segment]
    key_file_id: str | None
    gaps: list[tuple[int, int]]
    window_start_ms: int
    window_end_ms: int
    key_start_ms: int
    key_end_ms: int

    def playlist(self) -> list[Segment]:
        return list(self.segments)


def merge_spans(files: list[Recording]) -> list[tuple[int, int]]:
    """把文件主钟区间合并为互不相交（端点相接即合并）的区间列表。"""
    ordered = sorted(
        ((f.start_ms, f.end_ms) for f in files), key=lambda iv: (iv[0], iv[1])
    )
    merged: list[list[int]] = []
    for lo, hi in ordered:
        if not merged or lo > merged[-1][1]:
            merged.append([lo, hi])
        elif hi > merged[-1][1]:
            merged[-1][1] = hi
    return [(lo, hi) for lo, hi in merged]


def find_gaps(
    files: list[Recording], window_start: int, window_end: int
) -> list[tuple[int, int]]:
    """返回回看窗 ``[window_start, window_end]`` 内未被录像覆盖的区间。

    缺口以 ``(缺口起点, 缺口终点)`` 形式给出（主钟毫秒），例如
    ``(4000, 6000)`` 表示主钟 4000ms 到 6000ms 之间没有任何录像。
    端点相接的两段录像不算缺口。
    """
    gaps: list[tuple[int, int]] = []
    pos = window_start
    for lo, hi in merge_spans(files):
        if hi <= pos:
            continue
        if lo > pos:
            gaps.append((pos, lo))
        pos = max(pos, hi)
        if pos >= window_end:
            break
    if pos < window_end:
        gaps.append((pos, window_end))
    return [(a, b) for a, b in gaps if b > a]


def _greedy_tile(
    files: list[Recording], target_start: int, target_end: int
) -> list[Segment] | None:
    """用互不重叠、首尾相接的片段铺满主钟区间 ``[target_start, target_end]``。

    每一步在覆盖当前游标 ``cursor`` 的文件中，选主钟终点最远的一个（并列时
    取请求顺序靠前的文件），片段从 cursor 截到 ``min(文件终点, target_end)``。
    这是经典最少段区间覆盖贪心；无法推进时返回 ``None``（说明有缺口）。
    """
    segments: list[Segment] = []
    cursor = target_start
    while cursor < target_end:
        best_idx: int | None = None
        best_end: int | None = None
        for idx, f in enumerate(files):
            if f.start_ms <= cursor <= f.end_ms and f.end_ms > cursor:
                if best_end is None or f.end_ms > best_end:
                    best_end = f.end_ms
                    best_idx = idx
        if best_idx is None or best_end is None:
            return None
        chosen = files[best_idx]
        seg_end = min(best_end, target_end)
        segments.append(
            Segment(
                file_id=chosen.file_id,
                in_start_ms=cursor - chosen.start_ms,
                in_end_ms=seg_end - chosen.start_ms,
                master_start_ms=cursor,
                master_end_ms=seg_end,
            )
        )
        cursor = seg_end
    return segments


def plan_window(
    files: list[Recording],
    finish_ms: int,
    before_ms: int,
    after_ms: int,
    key_half_ms: int = KEY_HALF_MS,
) -> ReplayPlan:
    """规划回看播放单；业务拒绝时返回带 ``reason`` 的 :class:`ReplayPlan`。"""
    left = finish_ms - before_ms
    right = finish_ms + after_ms
    key_left = finish_ms - key_half_ms
    key_right = finish_ms + key_half_ms

    base = dict(
        window_start_ms=left,
        window_end_ms=right,
        key_start_ms=key_left,
        key_end_ms=key_right,
    )

    # 条件 1：整窗连续覆盖。
    gaps = find_gaps(files, left, right)
    if gaps:
        g0, g1 = gaps[0]
        more = f"（共 {len(gaps)} 处缺口）" if len(gaps) > 1 else ""
        return ReplayPlan(
            ok=False,
            reason=REASON_RECORDING_GAP,
            message=(
                f"回看窗 [{left}, {right}] 内录像不连续：主钟 {g0}–{g1}ms "
                f"存在缺口{more}，无法整段连续播放，不发播放单。"
            ),
            segments=[],
            key_file_id=None,
            gaps=gaps,
            **base,
        )

    # 条件 2：关键 1000ms 必须由同一个文件完整覆盖。
    key_files = [
        (idx, f)
        for idx, f in enumerate(files)
        if f.start_ms <= key_left and f.end_ms >= key_right
    ]
    if not key_files:
        return ReplayPlan(
            ok=False,
            reason=REASON_KEY_REQUIRES_SWITCH,
            message=(
                f"回看窗 [{left}, {right}] 虽可连续覆盖，但冲线关键区间 "
                f"[{key_left}, {key_right}]（冲线前后各 {key_half_ms}ms）"
                "没有任何单个录像文件能完整覆盖，关键画面必须换片，不发播放单。"
            ),
            segments=[],
            key_file_id=None,
            gaps=[],
            **base,
        )

    # 条件 3+4：枚举关键文件，求满足单片关键约束的最少段播放单。
    best_segments: list[Segment] | None = None
    best_key_file: str | None = None
    for _idx, key_file in key_files:
        key_a = max(left, key_file.start_ms)
        key_b = min(right, key_file.end_ms)
        # key_file 覆盖 K 且 W 包含 K，故 [key_a, key_b] 必含 K。
        left_segments = (
            _greedy_tile(files, left, key_a) if left < key_a else []
        )
        right_segments = (
            _greedy_tile(files, key_b, right) if key_b < right else []
        )
        if left_segments is None or right_segments is None:
            # 理论上整窗已覆盖时不会发生；保守跳过该候选。
            continue
        key_segment = Segment(
            file_id=key_file.file_id,
            in_start_ms=key_a - key_file.start_ms,
            in_end_ms=key_b - key_file.start_ms,
            master_start_ms=key_a,
            master_end_ms=key_b,
        )
        candidate = [*left_segments, key_segment, *right_segments]
        if best_segments is None or len(candidate) < len(best_segments):
            best_segments = candidate
            best_key_file = key_file.file_id

    if best_segments is None:
        # 防御性分支：覆盖检查与关键文件检查都通过时不应到达。
        return ReplayPlan(
            ok=False,
            reason=REASON_RECORDING_GAP,
            message="播放单规划失败：两侧分段无法衔接，请检查录像区间数据。",
            segments=[],
            key_file_id=None,
            gaps=find_gaps(files, left, right),
            **base,
        )

    problems = verify_partition(best_segments, left, right, key_left, key_right)
    if problems:
        # 同样属于不应发生的内部不变量破坏；给出明确原因而非错误播放单。
        return ReplayPlan(
            ok=False,
            reason=REASON_RECORDING_GAP,
            message="播放单自检未通过：" + "；".join(problems),
            segments=[],
            key_file_id=None,
            gaps=[],
            **base,
        )

    return ReplayPlan(
        ok=True,
        reason=None,
        message=(
            f"已生成 {len(best_segments)} 段播放单：关键画面由文件 "
            f"{best_key_file!r} 单片覆盖，各段首尾相接、同一时刻只播一次。"
        ),
        segments=best_segments,
        key_file_id=best_key_file,
        gaps=[],
        **base,
    )


def verify_partition(
    segments: list[Segment],
    window_start: int,
    window_end: int,
    key_start: int,
    key_end: int,
) -> list[str]:
    """校验播放单满足连续覆盖、无重叠、关键区间单片覆盖；返回问题列表。"""
    problems: list[str] = []
    if not segments:
        return ["播放单为空"]

    # 每段片内范围必须落在文件时长内（调用方传入的 Segment 已带主钟坐标，
    # 这里用主钟坐标与片内偏移的一致性做交叉检查由调用数据保证）。
    if segments[0].master_start_ms != window_start:
        problems.append(
            f"首段主钟起点 {segments[0].master_start_ms} != 窗起点 {window_start}"
        )
    if segments[-1].master_end_ms != window_end:
        problems.append(
            f"末段主钟止点 {segments[-1].master_end_ms} != 窗止点 {window_end}"
        )

    covered_key_by: str | None = None
    for i, seg in enumerate(segments):
        if seg.master_end_ms <= seg.master_start_ms:
            problems.append(f"第 {i + 1} 段时长非正: {seg.file_id}")
        if i > 0:
            prev = segments[i - 1]
            if seg.master_start_ms < prev.master_end_ms:
                problems.append(
                    f"第 {i}、{i + 1} 段主钟区间重叠 "
                    f"({prev.master_end_ms} > {seg.master_start_ms})，同一时刻会播两次"
                )
            elif seg.master_start_ms > prev.master_end_ms:
                problems.append(
                    f"第 {i}、{i + 1} 段之间有缺口 "
                    f"({prev.master_end_ms} -> {seg.master_start_ms})"
                )
        # 关键区间必须完整落在某一段内，且该段只引用一个文件（段天然单文件）。
        if (
            seg.master_start_ms <= key_start
            and seg.master_end_ms >= key_end
        ):
            if covered_key_by is not None and covered_key_by != seg.file_id:
                problems.append("关键区间被多个段覆盖")
            covered_key_by = seg.file_id

    if covered_key_by is None:
        problems.append(
            f"关键区间 [{key_start}, {key_end}] 未被任何单段完整覆盖"
        )
    return problems
