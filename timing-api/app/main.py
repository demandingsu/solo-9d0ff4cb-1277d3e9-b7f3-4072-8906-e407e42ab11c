"""步行赛计时 API。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``，Swagger 演示在 ``/docs``。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Body, Depends, FastAPI, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db, replay, schemas, services
from .db import Punch, RaceConfig, Station, StationOffset

@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="步行赛计时 API",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "各站按选手号 + 本机毫秒时刻报打卡（可乱序补传、同站多刷）；"
        "校正时刻 = 本机时刻 + 本站时差。按站序贪心取最早严格递增打卡链，"
        "返回最早完赛用时。时差更正可定时生效，生效前后按各自时差重判。\n\n"
        "新增 **冲线回看定位** `POST /replay/locate`：以完赛判定选中的终点卡"
        "校正时刻为冲线基准，结合请求提交的录像文件（编号/主钟起点/时长），"
        "在整窗连续覆盖、冲线前后各 500ms 由同一文件覆盖、同一时刻只播一次的"
        "约束下，返回片段数最少的播放单；未完赛、录像缺口或关键画面必须换片时"
        "返回对应原因且不发播放单。"
    ),
)


def get_session() -> Iterator[Session]:
    session = db.SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def require_race(session: Session) -> int:
    gun = services.get_gun(session)
    if gun is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="赛事尚未初始化，请先调用 POST /admin/setup",
        )
    return gun


def get_station_or_404(session: Session, name: str) -> Station:
    st = session.scalar(select(Station).where(Station.name == name))
    if st is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"未知站点: {name}",
        )
    return st


# ---------------------------------------------------------------------------
# 管理端
# ---------------------------------------------------------------------------


@app.post("/admin/setup", response_model=schemas.RaceInfo, tags=["管理端"])
def setup_race(
    payload: schemas.SetupRequest,
    session: Session = Depends(get_session),
) -> schemas.RaceInfo:
    """重置并初始化赛事：发令时刻 + 必经站序（末站为终点）。"""
    names = [s.name for s in payload.stations]
    if len(names) != len(set(names)):
        raise HTTPException(status_code=400, detail="站名必须唯一")

    # 全量重置
    session.query(Punch).delete()
    session.query(StationOffset).delete()
    session.query(Station).delete()
    session.query(RaceConfig).delete()
    session.flush()

    session.add(RaceConfig(id=1, gun_ms=payload.gun_ms))
    at_ms = services.now_ms()
    infos: list[schemas.StationInfo] = []
    for idx, s in enumerate(payload.stations, start=1):
        station = Station(seq=idx, name=s.name)
        station.offsets.append(
            StationOffset(offset_ms=s.initial_offset_ms, effective_from_ms=0)
        )
        session.add(station)
        session.flush()
        infos.append(
            schemas.StationInfo(
                seq=idx,
                name=s.name,
                active_offset_ms=s.initial_offset_ms,
                offset_versions=[
                    schemas.OffsetVersion(
                        offset_ms=s.initial_offset_ms, effective_from_ms=0
                    )
                ],
            )
        )
    return schemas.RaceInfo(
        initialized=True, gun_ms=payload.gun_ms, stations=infos, as_of_ms=at_ms
    )


@app.post("/admin/stations/{station_name}/offset", response_model=schemas.StationInfo, tags=["管理端"])
def correct_offset(
    station_name: str,
    payload: schemas.CorrectOffsetRequest,
    session: Session = Depends(get_session),
) -> schemas.StationInfo:
    """裁判更正一站时差。

    ``effective_from_ms`` 缺省为当前时刻；可给未来时刻。生效前查询成绩仍按
    旧时差，生效后该站全部历史与新打卡均按新时差重判。
    """
    if payload.station != station_name:
        raise HTTPException(status_code=400, detail="路径站名与请求体站名不一致")
    require_race(session)
    station = get_station_or_404(session, station_name)

    effective_from = (
        payload.effective_from_ms
        if payload.effective_from_ms is not None
        else services.now_ms()
    )
    last_version = max(station.offsets, key=lambda v: v.effective_from_ms)
    if effective_from < last_version.effective_from_ms:
        raise HTTPException(
            status_code=400,
            detail=(
                f"生效时刻 {effective_from} 早于已有更正的生效时刻 "
                f"{last_version.effective_from_ms}，时差版本只能按时间追加"
            ),
        )

    session.add(
        StationOffset(
            station_id=station.id,
            offset_ms=payload.new_offset_ms,
            effective_from_ms=effective_from,
        )
    )
    session.flush()
    session.refresh(station)
    return _station_info(session, station, services.now_ms())


@app.get("/race", response_model=schemas.RaceInfo, tags=["查询"])
def race_info(
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认服务端当前时刻"),
    session: Session = Depends(get_session),
) -> schemas.RaceInfo:
    at = at_ms if at_ms is not None else services.now_ms()
    gun = services.get_gun(session)
    if gun is None:
        return schemas.RaceInfo(initialized=False, as_of_ms=at)
    stations = services.stations_ordered(session)
    return schemas.RaceInfo(
        initialized=True,
        gun_ms=gun,
        stations=[_station_info(session, s, at) for s in stations],
        as_of_ms=at,
    )


def _station_info(session: Session, station: Station, at_ms: int) -> schemas.StationInfo:
    offsets = services.active_offsets(session, at_ms)
    active = offsets.get(station.id)
    return schemas.StationInfo(
        seq=station.seq,
        name=station.name,
        active_offset_ms=active.offset_ms if active else 0,
        offset_versions=[
            schemas.OffsetVersion(
                offset_ms=v.offset_ms, effective_from_ms=v.effective_from_ms
            )
            for v in station.offsets
        ],
    )


# ---------------------------------------------------------------------------
# 打卡上报
# ---------------------------------------------------------------------------


def _store_punch(session: Session, p: schemas.PunchRequest, received: int) -> Punch:
    require_race(session)
    station = get_station_or_404(session, p.station)
    row = Punch(
        bib=p.bib,
        station_id=station.id,
        local_ms=p.local_ms,
        received_ms=received,
    )
    session.add(row)
    session.flush()
    return row


@app.post("/punches", response_model=schemas.StoredPunch, status_code=201, tags=["打卡"])
def report_punch(
    payload: schemas.PunchRequest,
    session: Session = Depends(get_session),
) -> schemas.StoredPunch:
    """上报一笔打卡；乱序补传、同站多刷均接受，原始数据只追加。"""
    received = services.now_ms()
    row = _store_punch(session, payload, received)
    return schemas.StoredPunch(
        punch_id=row.id,
        bib=row.bib,
        station=payload.station,
        local_ms=row.local_ms,
        received_ms=row.received_ms,
    )


@app.post("/punches/batch", response_model=schemas.BatchAccepted, status_code=201, tags=["打卡"])
def report_batch(
    payload: schemas.PunchBatchRequest,
    session: Session = Depends(get_session),
) -> schemas.BatchAccepted:
    """批量补传打卡（同一提交内也允许同站多刷）。"""
    received = services.now_ms()
    stored: list[schemas.StoredPunch] = []
    for p in payload.punches:
        row = _store_punch(session, p, received)
        stored.append(
            schemas.StoredPunch(
                punch_id=row.id,
                bib=row.bib,
                station=p.station,
                local_ms=row.local_ms,
                received_ms=received,
            )
        )
    return schemas.BatchAccepted(accepted=len(stored), punches=stored)


# ---------------------------------------------------------------------------
# 成绩查询
# ---------------------------------------------------------------------------


def _judgement_to_response(
    session: Session, j: services.RaceJudgement
) -> schemas.ResultResponse:
    used = []
    for jp in j.used:
        st = j.station_by_id[jp.station_id]
        used.append(
            schemas.UsedPunch(
                seq=st.seq,
                station=st.name,
                punch_id=jp.punch_id,
                local_ms=jp.local_ms,
                offset_ms=jp.offset_ms,
                corrected_ms=jp.corrected_ms,
            )
        )
    return schemas.ResultResponse(
        bib=j.bib,
        status="finished" if j.finished else "dnf",
        as_of_ms=j.at_ms,
        gun_ms=j.gun_ms,
        elapsed_ms=j.elapsed_ms,
        used_punches=used,
        missing_stations=j.missing,
        stored_punches=j.stored_count,
    )


@app.get("/results/{bib}", response_model=schemas.ResultResponse, tags=["查询"])
def get_result(
    bib: str,
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认当前时刻"),
    session: Session = Depends(get_session),
) -> schemas.ResultResponse:
    """查询单个选手：返回最早完赛用时及所用打卡；凑不齐站序即 DNF。"""
    require_race(session)
    judgement = services.judge_bib(session, bib, at_ms=at_ms)
    return _judgement_to_response(session, judgement)


@app.get("/results", response_model=list[schemas.ResultResponse], tags=["查询"])
def list_results(
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认当前时刻"),
    session: Session = Depends(get_session),
) -> list[schemas.ResultResponse]:
    """所有出现过打卡的选手成绩一览。"""
    require_race(session)
    out = []
    for bib in services.list_bibs(session):
        out.append(_judgement_to_response(session, services.judge_bib(session, bib, at_ms=at_ms)))
    return out


@app.get("/punches/{bib}", response_model=schemas.RawPunchesResponse, tags=["查询"])
def get_raw_punches(
    bib: str,
    at_ms: int | None = Query(None, description="模拟查询时刻（毫秒），默认当前时刻"),
    session: Session = Depends(get_session),
) -> schemas.RawPunchesResponse:
    """查看选手的全部原始打卡及按当前生效时差换算的校正时刻。"""
    require_race(session)
    at = at_ms if at_ms is not None else services.now_ms()
    stations = {s.id: s for s in services.stations_ordered(session)}
    offsets = services.active_offsets(session, at)
    records = []
    for p in services.punches_for_bib(session, bib):
        off = offsets[p.station_id]
        records.append(
            schemas.PunchRecord(
                punch_id=p.id,
                station=stations[p.station_id].name,
                seq=stations[p.station_id].seq,
                local_ms=p.local_ms,
                offset_ms=off.offset_ms,
                corrected_ms=p.local_ms + off.offset_ms,
                received_ms=p.received_ms,
            )
        )
    records.sort(key=lambda r: (r.seq, r.corrected_ms, r.punch_id))
    return schemas.RawPunchesResponse(bib=bib, as_of_ms=at, punches=records)


# ---------------------------------------------------------------------------
# 冲线回看定位
# ---------------------------------------------------------------------------

ReplayLocateBody = Annotated[
    schemas.ReplayLocateRequest,
    Body(
        examples={
            "overlap-min-playlist": {
                "summary": "两台录像有重叠：冲线 T=GUN+5000，前看 2s 后看 3s",
                "value": {
                    "bib": "BIB-REV",
                    "before_ms": 2000,
                    "after_ms": 3000,
                    "recordings": [
                        {"file_id": "CAM-A", "start_ms": 1700000000000, "duration_ms": 6200},
                        {"file_id": "CAM-B", "start_ms": 1700000005800, "duration_ms": 6200},
                    ],
                },
            },
            "single-file-whole-window": {
                "summary": "一个长文件覆盖整窗，播放单只有 1 段",
                "value": {
                    "bib": "BIB-REV",
                    "before_ms": 500,
                    "after_ms": 500,
                    "recordings": [
                        {"file_id": "CAM-ONLY", "start_ms": 1700000000000, "duration_ms": 20000}
                    ],
                },
            },
        }
    ),
]


def _build_replay_response(
    payload: schemas.ReplayLocateRequest, as_of_ms: int, session: Session
) -> schemas.ReplayLocateResponse:
    # 复用现有完赛判定：终点卡即站序最大的终点站所选中的打卡。
    judgement = services.judge_bib(session, payload.bib, at_ms=as_of_ms)

    if not judgement.finished or not judgement.used:
        missing = list(judgement.missing)
        detail = f"，缺失站点：{', '.join(missing)}" if missing else ""
        return schemas.ReplayLocateResponse(
            ok=False,
            reason=replay.REASON_NOT_FINISHED,
            message=(
                f"选手 {payload.bib} 在取数时刻 {as_of_ms} 的现有完赛判定为未完赛"
                f"{detail}，没有选中的终点卡校正时刻，无法定位冲线画面，不发播放单。"
            ),
            bib=payload.bib,
            as_of_ms=as_of_ms,
            missing_stations=missing,
            stored_punches=judgement.stored_count,
        )

    finish_jp = judgement.used[-1]
    finish_station = judgement.station_by_id[finish_jp.station_id]
    files = [
        replay.Recording(r.file_id, r.start_ms, r.duration_ms)
        for r in payload.recordings
    ]
    plan = replay.plan_window(
        files,
        finish_ms=finish_jp.corrected_ms,
        before_ms=payload.before_ms,
        after_ms=payload.after_ms,
    )

    finish_card = schemas.ReplayFinishCard(
        punch_id=finish_jp.punch_id,
        station=finish_station.name,
        seq=finish_station.seq,
        local_ms=finish_jp.local_ms,
        offset_ms=finish_jp.offset_ms,
        corrected_ms=finish_jp.corrected_ms,
    )
    window = schemas.ReplayWindow(
        finish_ms=finish_jp.corrected_ms,
        before_ms=payload.before_ms,
        after_ms=payload.after_ms,
        start_ms=plan.window_start_ms,
        end_ms=plan.window_end_ms,
        key_start_ms=plan.key_start_ms,
        key_end_ms=plan.key_end_ms,
    )
    gaps = [schemas.ReplayGap(start_ms=a, end_ms=b) for a, b in plan.gaps]

    if not plan.ok:
        return schemas.ReplayLocateResponse(
            ok=False,
            reason=plan.reason,  # type: ignore[arg-type]
            message=plan.message,
            bib=payload.bib,
            as_of_ms=as_of_ms,
            finish=finish_card,
            window=window,
            key_file_id=None,
            segment_count=0,
            playlist=None,
            gaps=gaps,
            stored_punches=judgement.stored_count,
        )

    playlist = [
        schemas.ReplaySegment(
            seq=i + 1,
            file_id=seg.file_id,
            in_start_ms=seg.in_start_ms,
            in_end_ms=seg.in_end_ms,
            master_start_ms=seg.master_start_ms,
            master_end_ms=seg.master_end_ms,
        )
        for i, seg in enumerate(plan.segments)
    ]
    return schemas.ReplayLocateResponse(
        ok=True,
        reason=None,
        message=plan.message,
        bib=payload.bib,
        as_of_ms=as_of_ms,
        finish=finish_card,
        window=window,
        key_file_id=plan.key_file_id,
        segment_count=len(playlist),
        playlist=playlist,
        gaps=[],
        stored_punches=judgement.stored_count,
    )


@app.post(
    "/replay/locate",
    response_model=schemas.ReplayLocateResponse,
    tags=["回看定位"],
    summary="冲线回看定位：返回片段数最少的播放单",
    description=(
        "提交选手号、冲线前后回看毫秒数（各 ≥ 500）与各录像文件的编号、主钟起点、"
        "时长。以现有完赛判定选中的终点卡校正时刻 T 为基准：整窗 "
        "[T-before, T+after] 必须连续覆盖，且 [T-500, T+500] 必须由同一文件覆盖，"
        "各段首尾相接、同一时刻只播一次；满足时返回片段数最少的播放单"
        "（每段含文件编号与片内起止毫秒）。未完赛 / 录像缺口 / 关键画面必须换片时"
        "返回 `ok=false` 与对应 `reason`，不发播放单。"
        "定位以请求开始时（或 `?at_ms=` 指定时刻）已入库的打卡与当时生效的时差为准；"
        "生成期间打卡补传与时差更正照常提交。"
    ),
)
@app.post(
    "/replay",
    response_model=schemas.ReplayLocateResponse,
    tags=["回看定位"],
    summary="冲线回看定位（/replay/locate 的短路径别名）",
    include_in_schema=False,
)
@app.post(
    "/api/replay/locate",
    response_model=schemas.ReplayLocateResponse,
    tags=["回看定位"],
    summary="冲线回看定位（兼容别名）",
    include_in_schema=False,
)
@app.post(
    "/replay/position",
    response_model=schemas.ReplayLocateResponse,
    tags=["回看定位"],
    summary="冲线回看定位（兼容别名）",
    include_in_schema=False,
)
@app.post(
    "/api/replay",
    response_model=schemas.ReplayLocateResponse,
    tags=["回看定位"],
    summary="冲线回看定位（兼容别名）",
    include_in_schema=False,
)
def locate_replay(
    payload: ReplayLocateBody,
    at_ms: int | None = Query(
        None,
        description="模拟取数时刻（主钟毫秒）；缺省为请求开始的服务端当前时刻。"
        "本次定位以该时刻已入库的打卡和当时生效的时差为准。",
    ),
    session: Session = Depends(get_session),
) -> schemas.ReplayLocateResponse:
    # 快照时刻在任何取数之前确定：一次定位只认开始取数时的打卡与时差版本。
    as_of_ms = at_ms if at_ms is not None else services.now_ms()
    require_race(session)
    return _build_replay_response(payload, as_of_ms, session)


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}
