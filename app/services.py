"""领域服务：名单/观察、起航裁定通知、异议申请、交班清单。

关键业务规则（对应任务说明）：
1. 成绩员给在列抢线船签发起航裁定通知；通知里的重新起航判定与所据观察
   必须来自同一份已入账数据——签发在单个 BEGIN IMMEDIATE 事务内完成：
   读取当前有效观察 -> 计算重启判定 -> 把判定与观察快照一并冻结入账，
   并发更正无法插入两者之间。通知一旦签发不可变。
2. 重新起航判定（读时重算，倒序补记/更正后立即变化）：
   按事件时刻升序检查每条 outward，若存在 observed_at 不晚于它的 return，
   第一条满足条件的 outward 即重新起航时刻，所据退回取其之前最近一条 return。
3. 更正名单或观察、另发通知后，旧通知内容与申请期限照旧（通知行不可变，
   申请期限锚定旧通知的 issued_at）。
4. 船队凭通知号提交异议：按服务端入账时刻，签发未满受理窗口（默认 20 分钟，
   严格小于）才受理；每个通知号只收一单（UNIQUE + 事务查重双保险）。
5. 裁判凭申请号查原通知（响应内嵌通知不可变快照）并办结；重复办结 409。
6. 交班清单：开单时把当时全部待办（open）申请按受理顺序快照编号、分批返回；
   中途办结的申请仍留在原清单（清单行不可变），查最新待办须另开新清单；
   清单与申请均落 SQLite，重启后凭清单号/申请号可续查。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from collections import defaultdict
from datetime import timedelta
from typing import Any

from .db import transaction
from .errors import ApiError, Conflict, NotFound
from .schemas import ApplicationCloseIn, ApplicationIn, ObservationPatch
from .timeutil import now_utc, parse_dt, to_iso

# 异议受理窗口：签发后未满该秒数才受理。题目为 20 分钟；
# 可用环境变量缩短以便在核对脚本中实测超时拒绝路径（需重启进程生效）。
APPLICATION_WINDOW_SECONDS = int(os.environ.get("APPLICATION_WINDOW_SECONDS", "1200"))

SHEET_PAGE_LIMIT_DEFAULT = 20
SHEET_PAGE_LIMIT_MAX = 200


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# ---------------------------------------------------------------- 基础读取

def get_race(conn) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM race WHERE id = 1").fetchone()
    return dict(row) if row else None


def require_race(conn) -> dict[str, Any]:
    race = get_race(conn)
    if race is None:  # init_db 正常会建出，这里仅作防御
        raise NotFound("RACE_NOT_INITIALIZED", "单场比赛尚未初始化")
    return race


def _require_active_boat(conn, boat_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM ocs_boats WHERE boat_id = ? AND removed_at IS NULL", (boat_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "BOAT_NOT_IN_LIST", f"船 {boat_id} 不在当前抢线名单中")
    return dict(row)


def list_active_ocs(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM ocs_boats WHERE removed_at IS NULL ORDER BY added_at ASC, boat_id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def list_ocs_including_removed(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM ocs_boats ORDER BY added_at ASC, boat_id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def list_observations(
    conn,
    *,
    boat_id: str | None = None,
    kind: str | None = None,
    include_deleted: bool = False,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM observations WHERE 1=1"
    params: list[Any] = []
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    if boat_id is not None:
        sql += " AND boat_id = ?"
        params.append(boat_id)
    if kind is not None:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY observed_at ASC, created_at ASC, id ASC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_observation(conn, obs_id: str, *, include_deleted: bool = False) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM observations WHERE id = ?", (obs_id,)).fetchone()
    if row is None or (row["deleted_at"] is not None and not include_deleted):
        raise NotFound("OBSERVATION_NOT_FOUND", f"观察记录 {obs_id} 不存在或已删除")
    return dict(row)


# ---------------------------------------------------------------- 发令时刻

def set_start_time(conn, start_dt, note: str | None) -> dict[str, Any]:
    stamp = to_iso(start_dt)
    now = to_iso(now_utc())
    with transaction(conn):
        conn.execute(
            "UPDATE race SET start_time = ?, start_note = ?, updated_at = ? WHERE id = 1",
            (stamp, note, now),
        )
    return require_race(conn)


# ---------------------------------------------------------------- 抢线名单

def add_ocs_boat(conn, boat_id: str, note: str | None) -> dict[str, Any]:
    boat_id = boat_id.strip()
    if not boat_id:
        raise ApiError(422, "INVALID_BOAT_ID", "船号不能为空")
    now = to_iso(now_utc())
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM ocs_boats WHERE boat_id = ?", (boat_id,)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO ocs_boats (boat_id, note, added_at, removed_at) VALUES (?, ?, ?, NULL)",
                (boat_id, note, now),
            )
        elif row["removed_at"] is not None:
            # 更正后重新列入：复活原行，保留 added_at 历史
            conn.execute(
                "UPDATE ocs_boats SET removed_at = NULL, note = COALESCE(?, note) WHERE boat_id = ?",
                (note, boat_id),
            )
        elif note is not None:
            conn.execute("UPDATE ocs_boats SET note = ? WHERE boat_id = ?", (note, boat_id))
    row = conn.execute("SELECT * FROM ocs_boats WHERE boat_id = ?", (boat_id,)).fetchone()
    return dict(row)


def remove_ocs_boat(conn, boat_id: str) -> bool:
    now = to_iso(now_utc())
    with transaction(conn):
        cur = conn.execute(
            "UPDATE ocs_boats SET removed_at = ? "
            "WHERE boat_id = ? AND removed_at IS NULL",
            (now, boat_id),
        )
        return cur.rowcount > 0


def replace_ocs_list(conn, refs: list[dict[str, str | None]]) -> list[dict[str, Any]]:
    """整单替换：入参即新的在列名单；未出现的在列船标记 removed_at。"""
    normalized: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for ref in refs:
        bid = str(ref["boat_id"]).strip()
        if not bid:
            raise ApiError(422, "INVALID_BOAT_ID", "名单中存在空船号")
        if bid in seen:
            continue
        seen.add(bid)
        normalized.append((bid, ref.get("note")))

    now = to_iso(now_utc())
    with transaction(conn):
        active = {r["boat_id"]: dict(r) for r in list_active_ocs(conn)}
        for bid, note in normalized:
            row = conn.execute(
                "SELECT * FROM ocs_boats WHERE boat_id = ?", (bid,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO ocs_boats (boat_id, note, added_at, removed_at) "
                    "VALUES (?, ?, ?, NULL)",
                    (bid, note, now),
                )
            elif row["removed_at"] is not None:
                conn.execute(
                    "UPDATE ocs_boats SET removed_at = NULL, note = COALESCE(?, note) "
                    "WHERE boat_id = ?",
                    (note, bid),
                )
            elif note is not None:
                conn.execute("UPDATE ocs_boats SET note = ? WHERE boat_id = ?", (note, bid))
        for bid in active:
            if bid not in seen:
                conn.execute(
                    "UPDATE ocs_boats SET removed_at = ? WHERE boat_id = ? AND removed_at IS NULL",
                    (now, bid),
                )
    return list_active_ocs(conn)


# ---------------------------------------------------------------- 观察记录

def _insert_observation(
    conn,
    *,
    boat_id: str,
    kind: str,
    observed_at: Any,
    source: str,
    note: str | None,
) -> dict[str, Any]:
    """假设调用方已开启事务。"""
    boat_id = boat_id.strip()
    if not boat_id:
        raise ApiError(422, "INVALID_BOAT_ID", "观察记录缺少船号")
    if kind not in ("return", "outward"):
        raise ApiError(422, "INVALID_KIND", f"观察类型非法: {kind}")
    _require_active_boat(conn, boat_id)
    stamp = to_iso(parse_dt(observed_at, now_utc()))
    now = to_iso(now_utc())
    obs_id = new_id("obs")
    conn.execute(
        "INSERT INTO observations "
        "(id, boat_id, kind, observed_at, source, note, created_at, updated_at, deleted_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (obs_id, boat_id, kind, stamp, source, note, now, now),
    )
    return dict(conn.execute("SELECT * FROM observations WHERE id = ?", (obs_id,)).fetchone())


def create_observation(
    conn, *, boat_id: str, kind: str, observed_at: Any, source: str, note: str | None
) -> dict[str, Any]:
    with transaction(conn):
        return _insert_observation(
            conn,
            boat_id=boat_id,
            kind=kind,
            observed_at=observed_at,
            source=source,
            note=note,
        )


def update_observation(conn, obs_id: str, patch: ObservationPatch) -> dict[str, Any]:
    changes = patch.model_dump(exclude_unset=True)
    if not changes:
        return get_observation(conn, obs_id)
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM observations WHERE id = ?", (obs_id,)
        ).fetchone()
        if row is None or row["deleted_at"] is not None:
            raise NotFound("OBSERVATION_NOT_FOUND", f"观察记录 {obs_id} 不存在或已删除")
        if "boat_id" in changes:
            _require_active_boat(conn, changes["boat_id"].strip())
        sets: list[str] = []
        params: list[Any] = []
        for field in ("boat_id", "kind", "source", "note"):
            if field in changes:
                sets.append(f"{field} = ?")
                params.append(changes[field])
        if "observed_at" in changes:
            sets.append("observed_at = ?")
            params.append(to_iso(parse_dt(changes["observed_at"])))
        sets.append("updated_at = ?")
        params.append(to_iso(now_utc()))
        params.append(obs_id)
        conn.execute(f"UPDATE observations SET {', '.join(sets)} WHERE id = ?", params)
    return get_observation(conn, obs_id)


def delete_observation(conn, obs_id: str) -> None:
    now = to_iso(now_utc())
    with transaction(conn):
        cur = conn.execute(
            "UPDATE observations SET deleted_at = ?, updated_at = ? "
            "WHERE id = ? AND deleted_at IS NULL",
            (now, now, obs_id),
        )
        if cur.rowcount == 0:
            raise NotFound("OBSERVATION_NOT_FOUND", f"观察记录 {obs_id} 不存在或已删除")


# ---------------------------------------------------------------- 重新起航判定

def _restart_from(ret_obs: list[dict[str, Any]], out_obs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """退回后首次向赛道过线。

    对每条 outward（按事件时间升序），找时间不晚于它的最近一条 return；
    第一条存在前置 return 的 outward 即重新起航时刻。
    无任何「退回后过线」则返回 None（不构成重新起航）。
    """
    ret_times = [(parse_dt(o["observed_at"]), o) for o in ret_obs]
    for crossing in out_obs:
        crossing_dt = parse_dt(crossing["observed_at"])
        prior = [(rt, ro) for rt, ro in ret_times if rt <= crossing_dt]
        if prior:
            _return_dt, return_obs = max(prior, key=lambda item: item[0])
            return {
                "restarted": True,
                "restart_at": crossing["observed_at"],
                "return_at": return_obs["observed_at"],
                "outward_observation_id": crossing["id"],
                "return_observation_id": return_obs["id"],
            }
    return None


def compute_decision(conn, boat_id: str) -> dict[str, Any]:
    """基于当前有效观察实时计算某船的重新起航判定。"""
    boat_obs = list_observations(conn, boat_id=boat_id)
    ret_obs = sorted(
        [o for o in boat_obs if o["kind"] == "return"],
        key=lambda o: (parse_dt(o["observed_at"]), o["created_at"], o["id"]),
    )
    out_obs = sorted(
        [o for o in boat_obs if o["kind"] == "outward"],
        key=lambda o: (parse_dt(o["observed_at"]), o["created_at"], o["id"]),
    )
    restart = _restart_from(ret_obs, out_obs)
    return {
        "boat_id": boat_id,
        "restarted": restart is not None,
        "restart": restart,
        "return_count": len(ret_obs),
        "outward_count": len(out_obs),
        "observations": boat_obs,
    }


def evaluate_recall(conn) -> dict[str, Any]:
    """成绩员视图：当前在列各船的实时重新起航判定。"""
    server_time = to_iso(now_utc())
    race = get_race(conn)
    boats = list_active_ocs(conn)
    obs_rows = list_observations(conn)
    by_boat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for obs in obs_rows:
        by_boat[obs["boat_id"]].append(obs)

    boat_reports: list[dict[str, Any]] = []
    for boat in boats:
        bid = boat["boat_id"]
        boat_obs = by_boat.get(bid, [])
        ret_obs = sorted(
            [o for o in boat_obs if o["kind"] == "return"],
            key=lambda o: (parse_dt(o["observed_at"]), o["created_at"], o["id"]),
        )
        out_obs = sorted(
            [o for o in boat_obs if o["kind"] == "outward"],
            key=lambda o: (parse_dt(o["observed_at"]), o["created_at"], o["id"]),
        )
        restart = _restart_from(ret_obs, out_obs)
        boat_reports.append(
            {
                "boat_id": bid,
                "note": boat.get("note"),
                "added_at": boat.get("added_at"),
                "return_count": len(ret_obs),
                "outward_count": len(out_obs),
                "first_return_at": ret_obs[0]["observed_at"] if ret_obs else None,
                "restart": restart,
            }
        )
    return {
        "server_time": server_time,
        "start_time": race.get("start_time") if race else None,
        "application_window_seconds": APPLICATION_WINDOW_SECONDS,
        "boat_count": len(boats),
        "boats": boat_reports,
    }


def _dataset_fingerprint(obs_rows: list[dict[str, Any]]) -> str:
    """对一份观察数据集计算短指纹，便于核对通知所据数据版本。"""
    canonical = [
        {
            "id": o["id"],
            "boat_id": o["boat_id"],
            "kind": o["kind"],
            "observed_at": o["observed_at"],
            "source": o["source"],
        }
        for o in obs_rows
    ]
    blob = json.dumps(canonical, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 起航裁定通知

def notice_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["restarted"] = bool(data["restarted"])
    data["basis_observation_ids"] = json.loads(data.pop("basis_observation_ids"))
    data["snapshot"] = json.loads(data.pop("snapshot_json"))
    return data


def _issue_one_notice(conn, boat: dict[str, Any], note: str | None, now_iso: str) -> dict[str, Any]:
    """假设调用方已开启事务；读取-判定-快照入账在同一事务内完成。"""
    bid = boat["boat_id"]
    decision = compute_decision(conn, bid)
    obs_rows = decision["observations"]
    restart = decision["restart"]
    fingerprint = _dataset_fingerprint(obs_rows)
    # 受理期限 = 签发入账时刻 + 窗口（仅展示用；受理判定实时按窗口计算）
    deadline_dt = parse_dt(now_iso) + timedelta(seconds=APPLICATION_WINDOW_SECONDS)
    deadline_iso = to_iso(deadline_dt)

    basis_ids: list[str] = []
    if restart is not None:
        basis_ids = [restart["return_observation_id"], restart["outward_observation_id"]]

    snapshot = {
        "rule": "通知不可变：重启判定与所据观察为签发事务内读到的同一份有效数据；之后更正不影响本通知",
        "boat": {"boat_id": bid, "note": boat.get("note"), "added_at": boat.get("added_at")},
        "issued_at": now_iso,
        "application_window_seconds": APPLICATION_WINDOW_SECONDS,
        "application_deadline": deadline_iso,
        "dataset_fingerprint": fingerprint,
        "decision": {
            "restarted": decision["restarted"],
            "restart": restart,
            "return_count": decision["return_count"],
            "outward_count": decision["outward_count"],
        },
        "observations": obs_rows,
        "issue_note": note,
    }

    notice_id = new_id("ntc")
    conn.execute(
        "INSERT INTO notices "
        "(id, boat_id, issued_at, application_deadline, restarted, restart_at, return_at, "
        " outward_observation_id, return_observation_id, basis_observation_ids, "
        " dataset_fingerprint, snapshot_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            notice_id,
            bid,
            now_iso,
            deadline_iso,
            1 if restart is not None else 0,
            restart["restart_at"] if restart else None,
            restart["return_at"] if restart else None,
            restart["outward_observation_id"] if restart else None,
            restart["return_observation_id"] if restart else None,
            json.dumps(basis_ids, ensure_ascii=False),
            fingerprint,
            json.dumps(snapshot, ensure_ascii=False, default=str),
            now_iso,
        ),
    )
    row = conn.execute("SELECT * FROM notices WHERE id = ?", (notice_id,)).fetchone()
    return notice_to_dict(dict(row))


def issue_notices(conn, boat_id: str | None, note: str | None) -> list[dict[str, Any]]:
    """签发起航裁定通知。指定船号面向单船；省略则面向当前在列全部抢线船。

    另发通知只新增行，从不覆盖旧通知；旧通知的内容与申请期限保持不变。
    """
    now_iso = to_iso(now_utc())
    with transaction(conn):
        if boat_id is not None:
            boat = _require_active_boat(conn, boat_id.strip())
            targets = [boat]
        else:
            targets = list_active_ocs(conn)
            if not targets:
                raise ApiError(
                    409,
                    "EMPTY_RECALL_LIST",
                    "当前抢线名单为空，没有在列船只可签发起航裁定通知",
                )
        return [_issue_one_notice(conn, boat, note, now_iso) for boat in targets]


def get_notice(conn, notice_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM notices WHERE id = ?", (notice_id,)).fetchone()
    if row is None:
        raise NotFound("NOTICE_NOT_FOUND", f"起航裁定通知 {notice_id} 不存在")
    return notice_to_dict(dict(row))


def list_notices(conn, *, boat_id: str | None = None) -> list[dict[str, Any]]:
    if boat_id is not None:
        rows = conn.execute(
            "SELECT * FROM notices WHERE boat_id = ? ORDER BY issued_at ASC, id ASC",
            (boat_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM notices ORDER BY issued_at ASC, id ASC"
        ).fetchall()
    return [notice_to_dict(dict(r)) for r in rows]


# ---------------------------------------------------------------- 异议申请

def _application_with_notice(conn, row: dict[str, Any]) -> dict[str, Any]:
    app = dict(row)
    notice_row = conn.execute(
        "SELECT * FROM notices WHERE id = ?", (app["notice_id"],)
    ).fetchone()
    app["notice"] = notice_to_dict(dict(notice_row)) if notice_row is not None else None
    return app


def submit_application(conn, payload: ApplicationIn) -> dict[str, Any]:
    """船队凭通知号提交异议。

    - 通知号不存在 -> 404 NOTICE_NOT_FOUND；
    - 该通知号已有申请 -> 409 APPLICATION_ALREADY_EXISTS（每号只收一单）；
    - 按服务端入账时刻，签发未满窗口（严格小于）才受理，
      满窗口 -> 409 APPLICATION_WINDOW_CLOSED，不写申请。
    """
    now_dt = now_utc()
    now_iso = to_iso(now_dt)
    with transaction(conn):
        notice_row = conn.execute(
            "SELECT * FROM notices WHERE id = ?", (payload.notice_id,)
        ).fetchone()
        if notice_row is None:
            raise NotFound("NOTICE_NOT_FOUND", f"起航裁定通知 {payload.notice_id} 不存在")

        existing = conn.execute(
            "SELECT id FROM applications WHERE notice_id = ?", (payload.notice_id,)
        ).fetchone()
        if existing is not None:
            raise Conflict(
                "APPLICATION_ALREADY_EXISTS",
                f"通知 {payload.notice_id} 已有异议申请 {existing['id']}，每号只收一单",
                details={"notice_id": payload.notice_id, "application_id": existing["id"]},
            )

        issued_dt = parse_dt(notice_row["issued_at"])
        elapsed = (now_dt - issued_dt).total_seconds()
        if elapsed >= APPLICATION_WINDOW_SECONDS:
            raise Conflict(
                "APPLICATION_WINDOW_CLOSED",
                "该通知签发已满受理窗口，异议申请不予受理",
                details={
                    "notice_id": payload.notice_id,
                    "issued_at": notice_row["issued_at"],
                    "application_deadline": notice_row["application_deadline"],
                    "server_time": now_iso,
                    "elapsed_seconds": round(elapsed, 3),
                    "window_seconds": APPLICATION_WINDOW_SECONDS,
                },
            )

        app_id = new_id("apn")
        try:
            conn.execute(
                "INSERT INTO applications "
                "(id, notice_id, boat_id, statement, submitted_by, submitted_at, status, "
                " closed_at, resolution, resolution_note, handled_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open', NULL, NULL, NULL, NULL, ?, ?)",
                (
                    app_id,
                    notice_row["id"],
                    notice_row["boat_id"],
                    payload.statement,
                    payload.submitted_by,
                    now_iso,
                    now_iso,
                    now_iso,
                ),
            )
        except sqlite3.IntegrityError:
            # UNIQUE(notice_id) 兜底：极端并发下事务查重之后仍撞键时，按“每号一单”拒绝
            raise Conflict(
                "APPLICATION_ALREADY_EXISTS",
                f"通知 {payload.notice_id} 已有异议申请，每号只收一单",
                details={"notice_id": payload.notice_id},
            )
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        return _application_with_notice(conn, dict(row))


def get_application(conn, app_id: str) -> dict[str, Any]:
    """裁判凭申请号查申请及原通知（内嵌不可变通知快照）。"""
    row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
    if row is None:
        raise NotFound("APPLICATION_NOT_FOUND", f"异议申请 {app_id} 不存在")
    return _application_with_notice(conn, dict(row))


def list_applications(conn, *, status: str | None = None) -> list[dict[str, Any]]:
    # 受理顺序：submitted_at 升序、同刻按 id
    if status is not None:
        rows = conn.execute(
            "SELECT * FROM applications WHERE status = ? ORDER BY submitted_at ASC, id ASC",
            (status,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM applications ORDER BY submitted_at ASC, id ASC"
        ).fetchall()
    return [_application_with_notice(conn, dict(r)) for r in rows]


def close_application(conn, app_id: str, payload: ApplicationCloseIn | None) -> dict[str, Any]:
    """裁判办结申请；已办结的再次办结返回 409，不改变原办结结果。"""
    now_iso = to_iso(now_utc())
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM applications WHERE id = ?", (app_id,)
        ).fetchone()
        if row is None:
            raise NotFound("APPLICATION_NOT_FOUND", f"异议申请 {app_id} 不存在")
        if row["status"] == "closed":
            raise Conflict(
                "APPLICATION_ALREADY_CLOSED",
                f"异议申请 {app_id} 已办结，不能重复办结",
                details={
                    "application_id": app_id,
                    "closed_at": row["closed_at"],
                    "resolution": row["resolution"],
                },
            )
        resolution = (payload.resolution if payload and payload.resolution else "other")
        note = payload.resolution_note if payload else None
        handled_by = payload.handled_by if payload else None
        conn.execute(
            "UPDATE applications SET status = 'closed', closed_at = ?, resolution = ?, "
            "resolution_note = ?, handled_by = ?, updated_at = ? WHERE id = ?",
            (now_iso, resolution, note, handled_by, now_iso, app_id),
        )
        row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
        return _application_with_notice(conn, dict(row))


# ---------------------------------------------------------------- 交班清单

def _sheet_header(conn, sheet_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM handover_sheets WHERE id = ?", (sheet_id,)
    ).fetchone()
    if row is None:
        raise NotFound("SHEET_NOT_FOUND", f"交班清单 {sheet_id} 不存在")
    return dict(row)


def create_handover_sheet(conn, note: str | None) -> dict[str, Any]:
    """开一份交班清单：把开单瞬间全部待办（open）申请按受理顺序快照编号。

    清单行一经写入不再变更；申请之后办结仍留在原清单，实时状态随项返回。
    """
    now_iso = to_iso(now_utc())
    with transaction(conn):
        pending = conn.execute(
            "SELECT * FROM applications WHERE status = 'open' ORDER BY submitted_at ASC, id ASC"
        ).fetchall()
        sheet_id = new_id("sht")
        conn.execute(
            "INSERT INTO handover_sheets (id, note, item_count, created_at) VALUES (?, ?, ?, ?)",
            (sheet_id, note, len(pending), now_iso),
        )
        for seq, app_row in enumerate(pending, start=1):
            conn.execute(
                "INSERT INTO handover_sheet_items "
                "(sheet_id, seq, application_id, notice_id, boat_id, submitted_at, status_snapshot) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    sheet_id,
                    seq,
                    app_row["id"],
                    app_row["notice_id"],
                    app_row["boat_id"],
                    app_row["submitted_at"],
                    app_row["status"],
                ),
            )
        header = _sheet_header(conn, sheet_id)
        items = _list_sheet_items(conn, sheet_id, limit=SHEET_PAGE_LIMIT_DEFAULT, after_seq=0)
    return {"sheet": header, **items}


def _list_sheet_items(conn, sheet_id: str, *, limit: int, after_seq: int) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT i.*, a.status AS current_status, a.closed_at AS current_closed_at, "
        "       a.resolution AS current_resolution "
        "FROM handover_sheet_items i "
        "LEFT JOIN applications a ON a.id = i.application_id "
        "WHERE i.sheet_id = ? AND i.seq > ? "
        "ORDER BY i.seq ASC LIMIT ?",
        (sheet_id, after_seq, limit),
    ).fetchall()
    items = [dict(r) for r in rows]
    # 仅当本页取满且其后确实还有行时才给出游标，末页游标为 null
    next_cursor = None
    if len(items) == limit:
        last_seq = items[-1]["seq"]
        has_more = conn.execute(
            "SELECT 1 FROM handover_sheet_items WHERE sheet_id = ? AND seq > ? LIMIT 1",
            (sheet_id, last_seq),
        ).fetchone()
        if has_more is not None:
            next_cursor = last_seq
    return {
        "items": items,
        "returned": len(items),
        "limit": limit,
        "next_cursor": next_cursor,
    }


def get_handover_sheet(
    conn, sheet_id: str, *, limit: int = SHEET_PAGE_LIMIT_DEFAULT, after_seq: int = 0
) -> dict[str, Any]:
    header = _sheet_header(conn, sheet_id)
    page = _list_sheet_items(conn, sheet_id, limit=limit, after_seq=after_seq)
    return {"sheet": header, **page}


def list_handover_sheets(conn, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM handover_sheets ORDER BY created_at DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 演示/核对辅助

def reset_all(conn) -> None:
    """清空全部业务数据并把 race 复位（供演示/核对脚本）。"""
    with transaction(conn):
        for table in (
            "handover_sheet_items",
            "handover_sheets",
            "applications",
            "notices",
            "observations",
            "ocs_boats",
        ):
            conn.execute(f"DELETE FROM {table}")
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name IN ('handover_sheet_items')"
        )
        conn.execute(
            "UPDATE race SET start_time = NULL, start_note = NULL, updated_at = ? WHERE id = 1",
            (to_iso(now_utc()),),
        )


def seed_demo() -> bool:
    """空库时播种演示数据：两艘抢线船及示例观察，便于在 /docs 直接签发通知。"""
    from .db import connect

    conn = connect()
    try:
        boats = list_ocs_including_removed(conn)
        obs_count = conn.execute("SELECT COUNT(*) AS c FROM observations").fetchone()["c"]
        notice_count = conn.execute("SELECT COUNT(*) AS c FROM notices").fetchone()["c"]
        if boats or obs_count or notice_count:
            return False
        now_dt = now_utc()
        now_iso = to_iso(now_dt)
        with transaction(conn):
            conn.execute(
                "UPDATE race SET start_time = ?, updated_at = ? WHERE id = 1", (now_iso, now_iso)
            )
            for bid, note in (
                ("GBR-1", "示例：发令时位于起航侧前方（抢线）"),
                ("FRA-2", "示例：发令时位于起航侧前方（抢线）"),
            ):
                conn.execute(
                    "INSERT INTO ocs_boats (boat_id, note, added_at, removed_at) "
                    "VALUES (?, ?, ?, NULL)",
                    (bid, note, now_iso),
                )
            demo_obs = [
                # GBR-1：先退回（+10s）后再次过线（+20s）-> 构成重新起航
                ("GBR-1", "return", now_dt + timedelta(seconds=10), "field", "示例：船身完全退回起航侧"),
                ("GBR-1", "outward", now_dt + timedelta(seconds=20), "field", "示例：退回后再次向赛道过线"),
                # FRA-2：只有再次过线（+15s），无退回 -> 不构成重新起航
                ("FRA-2", "outward", now_dt + timedelta(seconds=15), "field", "示例：未见退回即过线"),
            ]
            for bid, kind, when, source, note in demo_obs:
                conn.execute(
                    "INSERT INTO observations "
                    "(id, boat_id, kind, observed_at, source, note, created_at, updated_at, deleted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (new_id("obs"), bid, kind, to_iso(when), source, note, now_iso, now_iso),
                )
        return True
    finally:
        conn.close()
