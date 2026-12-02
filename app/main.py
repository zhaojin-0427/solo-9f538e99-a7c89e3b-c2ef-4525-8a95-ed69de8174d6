"""FastAPI 单场 API：抢线船起航裁定通知、异议申请与交班清单。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：
    /docs          Swagger UI（根路径 / 会跳转到此）
    /openapi.json
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse

from . import services
from .db import connect, init_db
from .errors import ApiError
from .schemas import (
    ApplicationCloseIn,
    ApplicationIn,
    BoatIn,
    HandoverSheetIn,
    NoticeIssueIn,
    ObservationIn,
    ObservationPatch,
    RecallListIn,
    StartIn,
)
from .timeutil import now_utc, to_iso

TAGS = [
    {"name": "meta", "description": "健康检查与服务端时间（含异议受理窗口）"},
    {"name": "race", "description": "单场发令时刻与演示复位"},
    {"name": "recall-list", "description": "抢线（OCS）名单登记与更正"},
    {"name": "observations", "description": "退回 / 再次过线观察的登记与更正"},
    {"name": "scoring", "description": "成绩员视图：各船实时重新起航判定"},
    {"name": "notices", "description": "起航裁定通知签发与查询（通知不可变）"},
    {"name": "applications", "description": "船队异议申请、裁判查原通知与办结"},
    {"name": "handover", "description": "交班清单：开单快照待办、分批续查"},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if os.environ.get("SEED_DEMO", "1").lower() not in ("0", "false", "no", ""):
        services.seed_demo()
    yield


app = FastAPI(
    title="抢线船起航裁定与异议受理 API（单场）",
    version="1.0.0",
    description=(
        "成绩员给在列抢线船签发起航裁定通知（重启判定与所据观察同事务冻结、"
        "通知不可变）；船队凭通知号在受理窗口内提交异议（每号一单）；"
        "裁判凭申请号查原通知并办结；交班可开清单快照待办、分批返回、重启续查。\n\n"
        "所有时间均为 UTC ISO-8601；受理期限一律以服务端入账时钟为准。"
    ),
    openapi_tags=TAGS,
    lifespan=lifespan,
)


def get_db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(
        status_code=exc.status_code,
        content=jsonable_encoder(
            {"error": {"code": exc.code, "message": exc.message, "details": exc.details}}
        ),
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content=jsonable_encoder(
            {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数校验失败",
                    "details": exc.errors(),
                }
            }
        ),
    )


# ---------------------------------------------------------------- meta

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["meta"], summary="健康检查")
def health():
    return {
        "status": "ok",
        "service": "solo-start-ruling-api",
        "server_time": to_iso(now_utc()),
    }


@app.get("/api/time", tags=["meta"], summary="服务端当前时间与异议受理窗口秒数")
def server_time():
    return {
        "server_time": to_iso(now_utc()),
        "application_window_seconds": services.APPLICATION_WINDOW_SECONDS,
    }


# ---------------------------------------------------------------- race

@app.get("/api/race", tags=["race"], summary="查看单场比赛上下文")
def get_race(conn=Depends(get_db)):
    race = services.require_race(conn)
    return {"race": race, "server_time": to_iso(now_utc())}


@app.post("/api/race/start", tags=["race"], summary="登记发令时刻")
def set_start(body: StartIn, conn=Depends(get_db)):
    start_dt = body.start_time or now_utc()
    race = services.set_start_time(conn, start_dt, body.note)
    return {"race": race, "server_time": to_iso(now_utc()), "start_time": race["start_time"]}


@app.post(
    "/api/admin/reset",
    tags=["race"],
    summary="清空并复位单场数据（演示/核对脚本用，无鉴权）",
)
def admin_reset(conn=Depends(get_db)):
    services.reset_all(conn)
    return {"reset": True, "server_time": to_iso(now_utc())}


# ---------------------------------------------------------------- recall list

@app.get(
    "/api/recall/list",
    tags=["recall-list"],
    summary="查看抢线名单（含已更正移除的船需 ?include_removed=true）",
)
def get_recall_list(include_removed: bool = Query(False), conn=Depends(get_db)):
    boats = (
        services.list_ocs_including_removed(conn)
        if include_removed
        else services.list_active_ocs(conn)
    )
    race = services.require_race(conn)
    return {"start_time": race["start_time"], "boats": boats, "count": len(boats)}


@app.post(
    "/api/recall/boats",
    tags=["recall-list"],
    status_code=201,
    summary="登记一艘抢线船（重复登记幂等；曾移除的船会重新列入）",
)
def add_recall_boat(body: BoatIn, conn=Depends(get_db)):
    boat = services.add_ocs_boat(conn, body.boat_id, body.note)
    return {"boat": boat}


@app.delete(
    "/api/recall/boats/{boat_id}",
    tags=["recall-list"],
    summary="从抢线名单更正移除一艘船（观察保留；已发通知不受影响）",
)
def delete_recall_boat(boat_id: str, conn=Depends(get_db)):
    removed = services.remove_ocs_boat(conn, boat_id)
    if not removed:
        raise ApiError(404, "BOAT_NOT_IN_LIST", f"船 {boat_id} 不在当前抢线名单中")
    return {"removed": True, "boat_id": boat_id}


@app.put(
    "/api/recall/list",
    tags=["recall-list"],
    summary="整单更正抢线名单（入参即新名单，未出现的在列船标记移除）",
)
def replace_recall_list(body: RecallListIn, conn=Depends(get_db)):
    refs = []
    for item in body.boats:
        if isinstance(item, str):
            refs.append({"boat_id": item, "note": None})
        else:
            refs.append({"boat_id": item.boat_id, "note": item.note})
    boats = services.replace_ocs_list(conn, refs)
    return {"boats": boats, "count": len(boats)}


# ---------------------------------------------------------------- observations

@app.get(
    "/api/observations",
    tags=["observations"],
    summary="查询观察记录（默认按事件时刻升序，排除已删除）",
)
def list_observations(
    boat_id: str | None = Query(None),
    kind: str | None = Query(None, pattern="^(return|outward)$"),
    include_deleted: bool = Query(False),
    conn=Depends(get_db),
):
    items = services.list_observations(
        conn, boat_id=boat_id, kind=kind, include_deleted=include_deleted
    )
    return {"observations": items, "count": len(items)}


@app.post(
    "/api/observations",
    tags=["observations"],
    status_code=201,
    summary="登记单条观察（observed_at 可早于既有记录=倒序补记；船须在列）",
)
def create_observation(body: ObservationIn, conn=Depends(get_db)):
    obs = services.create_observation(
        conn,
        boat_id=body.boat_id,
        kind=body.kind,
        observed_at=body.observed_at,
        source=body.source,
        note=body.note,
    )
    return {"observation": obs}


@app.get("/api/observations/{obs_id}", tags=["observations"], summary="查看单条观察")
def get_observation(obs_id: str, conn=Depends(get_db)):
    return {"observation": services.get_observation(conn, obs_id)}


@app.patch(
    "/api/observations/{obs_id}",
    tags=["observations"],
    summary="更正单条观察（时间/类型/船号/来源/备注；已发通知快照不受影响）",
)
def patch_observation(obs_id: str, body: ObservationPatch, conn=Depends(get_db)):
    return {"observation": services.update_observation(conn, obs_id, body)}


@app.delete(
    "/api/observations/{obs_id}",
    tags=["observations"],
    summary="删除单条观察（软删除；已发通知中的快照不受影响）",
)
def delete_observation(obs_id: str, conn=Depends(get_db)):
    services.delete_observation(conn, obs_id)
    return {"deleted": True, "id": obs_id}


# ---------------------------------------------------------------- scoring

@app.get(
    "/api/scoring/restart-times",
    tags=["scoring"],
    summary="成绩员视图：各在列抢线船的实时重新起航判定（退回后首次向赛道过线）",
)
def restart_times(conn=Depends(get_db)):
    return services.evaluate_recall(conn)


# ---------------------------------------------------------------- notices

@app.post(
    "/api/notices",
    tags=["notices"],
    status_code=201,
    summary="签发起航裁定通知（单船或在列全船；判定与所据观察同事务冻结，通知不可变）",
)
def issue_notice(body: NoticeIssueIn, conn=Depends(get_db)):
    notices = services.issue_notices(conn, body.boat_id, body.note)
    return {
        "notices": notices,
        "count": len(notices),
        "server_time": to_iso(now_utc()),
    }


@app.get(
    "/api/notices",
    tags=["notices"],
    summary="列出起航裁定通知（可按船号过滤；最早签发在前，旧通知保留）",
)
def list_notices(boat_id: str | None = Query(None), conn=Depends(get_db)):
    notices = services.list_notices(conn, boat_id=boat_id)
    return {"notices": notices, "count": len(notices)}


@app.get(
    "/api/notices/{notice_id}",
    tags=["notices"],
    summary="按通知号查原通知（含签发时冻结的判定与观察快照）",
)
def get_notice(notice_id: str, conn=Depends(get_db)):
    return {"notice": services.get_notice(conn, notice_id)}


# ---------------------------------------------------------------- applications

@app.post(
    "/api/applications",
    tags=["applications"],
    status_code=201,
    summary="船队凭通知号提交异议（窗口内受理、每号一单）",
)
def submit_application(body: ApplicationIn, conn=Depends(get_db)):
    app_data = services.submit_application(conn, body)
    return {"application": app_data, "server_time": to_iso(now_utc())}


@app.get(
    "/api/applications",
    tags=["applications"],
    summary="列出异议申请（受理顺序；可按 status=open/closed 过滤待办）",
)
def list_applications(
    status: str | None = Query(None, pattern="^(open|closed)$"),
    conn=Depends(get_db),
):
    apps = services.list_applications(conn, status=status)
    return {"applications": apps, "count": len(apps)}


@app.get(
    "/api/applications/{app_id}",
    tags=["applications"],
    summary="裁判凭申请号查申请及原通知（内嵌不可变通知快照）",
)
def get_application(app_id: str, conn=Depends(get_db)):
    return {"application": services.get_application(conn, app_id)}


@app.post(
    "/api/applications/{app_id}/close",
    tags=["applications"],
    summary="裁判办结申请（空 body 亦可；重复办结 409）",
)
def close_application(app_id: str, body: ApplicationCloseIn | None = None, conn=Depends(get_db)):
    app_data = services.close_application(conn, app_id, body)
    return {"application": app_data, "server_time": to_iso(now_utc())}


# ---------------------------------------------------------------- handover

@app.post(
    "/api/handover/sheets",
    tags=["handover"],
    status_code=201,
    summary="交班开清单：快照开单时全部待办（按受理顺序编号），返回首批",
)
def create_sheet(body: HandoverSheetIn | None = None, conn=Depends(get_db)):
    note = body.note if body else None
    return services.create_handover_sheet(conn, note)


@app.get(
    "/api/handover/sheets",
    tags=["handover"],
    summary="列出交班清单（最近开单在前）",
)
def list_sheets(limit: int = Query(50, ge=1, le=200), conn=Depends(get_db)):
    sheets = services.list_handover_sheets(conn, limit)
    return {"sheets": sheets, "count": len(sheets)}


@app.get(
    "/api/handover/sheets/{sheet_id}",
    tags=["handover"],
    summary="按清单号分批续查（?after_seq=上一批最后序号 &limit=，重启后仍可续查）",
)
def get_sheet(
    sheet_id: str,
    after_seq: int = Query(0, ge=0, description="返回序号大于该值的清单行"),
    limit: int = Query(20, ge=1, le=200),
    conn=Depends(get_db),
):
    return services.get_handover_sheet(conn, sheet_id, limit=limit, after_seq=after_seq)
