"""请求 / 响应模型。所有时间字段均为 Unix 毫秒整数。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StationSetup(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, examples=["cp1"])
    initial_offset_ms: int = Field(0, description="建站初始时差（本机 -> 主钟）")


class SetupRequest(BaseModel):
    """初始化赛事：清空旧数据，写入发令时刻与必经站序。"""

    gun_ms: int = Field(..., description="发令时刻，主钟 Unix 毫秒")
    stations: list[StationSetup] = Field(
        ..., min_length=1, description="按必经顺序给出，末站即终点"
    )


class PunchRequest(BaseModel):
    bib: str = Field(..., min_length=1, max_length=32)
    station: str = Field(..., min_length=1, max_length=64, description="站名")
    local_ms: int = Field(..., description="该站本机打卡毫秒时刻")


class PunchBatchRequest(BaseModel):
    punches: list[PunchRequest] = Field(..., min_length=1)


class PunchRecord(BaseModel):
    punch_id: int
    station: str
    seq: int
    local_ms: int
    offset_ms: int
    corrected_ms: int
    received_ms: int


class StoredPunch(BaseModel):
    punch_id: int
    bib: str
    station: str
    local_ms: int
    received_ms: int


class CorrectOffsetRequest(BaseModel):
    station: str = Field(..., min_length=1, max_length=64)
    new_offset_ms: int = Field(..., description="更正后的时差（本机 -> 主钟）")
    effective_from_ms: int | None = Field(
        None,
        description="生效的主钟毫秒时刻；缺省为服务端当前时刻。"
        "可指定未来时刻，生效前成绩仍按旧时差计算。",
    )


class OffsetVersion(BaseModel):
    offset_ms: int
    effective_from_ms: int


class StationInfo(BaseModel):
    seq: int
    name: str
    active_offset_ms: int
    offset_versions: list[OffsetVersion]


class RaceInfo(BaseModel):
    initialized: bool
    gun_ms: int | None = None
    stations: list[StationInfo] = Field(default_factory=list)
    as_of_ms: int


class UsedPunch(BaseModel):
    seq: int
    station: str
    punch_id: int
    local_ms: int
    offset_ms: int
    corrected_ms: int


class ResultResponse(BaseModel):
    bib: str
    status: str = Field(..., description="finished 或 dnf")
    as_of_ms: int
    gun_ms: int | None = None
    elapsed_ms: int | None = Field(None, description="最早完赛用时（末站校正时刻 - 发令）")
    used_punches: list[UsedPunch] = Field(default_factory=list)
    missing_stations: list[str] = Field(
        default_factory=list, description="DNF 时无法凑齐的站（按站序）"
    )
    stored_punches: int = Field(0, description="该选手名下原始打卡总数")


class RawPunchesResponse(BaseModel):
    bib: str
    as_of_ms: int
    punches: list[PunchRecord] = Field(default_factory=list)


class BatchAccepted(BaseModel):
    accepted: int
    punches: list[StoredPunch]


# ---------------------------------------------------------------------------
# 冲线回看定位
# ---------------------------------------------------------------------------


class ReplayRecordingIn(BaseModel):
    """一个录像文件：编号 + 主钟起点 + 时长（毫秒）。"""

    file_id: str = Field(
        ..., min_length=1, max_length=64, description="录像文件编号（同次提交内唯一）"
    )
    start_ms: int = Field(
        ..., description="该文件第一帧对应的主钟毫秒时刻（主钟起点）"
    )
    duration_ms: int = Field(
        ..., gt=0, description="文件时长（毫秒），文件覆盖到 start_ms + duration_ms"
    )


class ReplayLocateRequest(BaseModel):
    """回看定位请求：选手号 + 冲线前后回看毫秒数 + 各录像文件元数据。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "bib": "BIB-REV",
                "before_ms": 2000,
                "after_ms": 3000,
                "recordings": [
                    {"file_id": "CAM-A", "start_ms": 1700000000000, "duration_ms": 6200},
                    {"file_id": "CAM-B", "start_ms": 1700000005800, "duration_ms": 6200},
                ],
            }
        }
    )

    bib: str = Field(..., min_length=1, max_length=32, description="选手号")
    before_ms: int = Field(
        ..., ge=500, description="冲线时刻之前要看的毫秒数，至少 500"
    )
    after_ms: int = Field(
        ..., ge=500, description="冲线时刻之后要看的毫秒数，至少 500"
    )
    recordings: list[ReplayRecordingIn] = Field(
        ..., min_length=1, description="本次定位可用的全部录像文件（编号/主钟起点/时长）"
    )

    @model_validator(mode="after")
    def _unique_file_ids(self) -> "ReplayLocateRequest":
        ids = [r.file_id for r in self.recordings]
        if len(ids) != len(set(ids)):
            dup = sorted({fid for fid in ids if ids.count(fid) > 1})
            raise ValueError(f"录像文件编号必须唯一，重复编号: {', '.join(dup)}")
        return self


class ReplayFinishCard(BaseModel):
    """定位实际采用的终点卡：现有完赛判定选中的末站打卡。"""

    punch_id: int
    station: str = Field(..., description="终点站名（站序最大的站）")
    seq: int
    local_ms: int
    offset_ms: int = Field(..., description="定位快照时刻生效的终点站时差")
    corrected_ms: int = Field(..., description="终点卡校正主钟时刻 T，回看窗以此为中心")


class ReplayWindow(BaseModel):
    finish_ms: int = Field(..., description="冲线主钟时刻 T（终点卡校正时刻）")
    before_ms: int
    after_ms: int
    start_ms: int = Field(..., description="回看窗起点 T - before_ms")
    end_ms: int = Field(..., description="回看窗止点 T + after_ms")
    key_start_ms: int = Field(..., description="关键区间起点 T - 500")
    key_end_ms: int = Field(..., description="关键区间止点 T + 500")


class ReplaySegment(BaseModel):
    """播放单中的一段：在 ``file_id`` 文件内播放 ``in_start_ms..in_end_ms``。"""

    seq: int = Field(..., description="播放顺序，从 1 开始")
    file_id: str
    in_start_ms: int = Field(..., description="片内起点毫秒（相对该文件主钟起点）")
    in_end_ms: int = Field(..., description="片内止点毫秒（相对该文件主钟起点）")
    master_start_ms: int = Field(..., description="本段起点对应的主钟毫秒（审计用）")
    master_end_ms: int = Field(..., description="本段止点对应的主钟毫秒（审计用）")


class ReplayGap(BaseModel):
    start_ms: int = Field(..., description="缺口起点主钟毫秒")
    end_ms: int = Field(..., description="缺口终点主钟毫秒")


ReplayRejectReason = Literal[
    "not_finished",
    "recording_gap",
    "key_requires_switch",
]


class ReplayLocateResponse(BaseModel):
    """回看定位结果。

    成功时 ``ok=true`` 且 ``playlist`` 为片段数最少的播放单；
    业务拒绝时 ``ok=false``、``reason`` 给出原因、``playlist=null``。
    输入格式错误仍由 FastAPI 返回 422，赛事未初始化返回 409。
    """

    ok: bool
    reason: ReplayRejectReason | None = Field(
        None,
        description="拒绝原因：not_finished 未完赛 / recording_gap 录像缺口 / "
        "key_requires_switch 关键画面必须换片",
    )
    message: str = Field(..., description="中文结论说明")
    bib: str
    as_of_ms: int = Field(
        ..., description="本次定位取数开始时刻；打卡快照与生效时差均以此时刻为准"
    )
    finish: ReplayFinishCard | None = None
    window: ReplayWindow | None = None
    key_file_id: str | None = Field(
        None, description="完整覆盖冲线前后各 500ms 的文件编号（成功时即关键段文件）"
    )
    segment_count: int = Field(0, description="播放单片段数（成功时为满足约束的最小值）")
    playlist: list[ReplaySegment] | None = Field(
        None, description="播放单：按顺序列出每段的文件编号与片内起止毫秒"
    )
    gaps: list[ReplayGap] = Field(default_factory=list, description="recording_gap 时的缺口列表")
    missing_stations: list[str] = Field(
        default_factory=list, description="not_finished 时缺失的站（按站序）"
    )
    stored_punches: int = Field(0, description="该选手名下已入库原始打卡数（快照时）")
