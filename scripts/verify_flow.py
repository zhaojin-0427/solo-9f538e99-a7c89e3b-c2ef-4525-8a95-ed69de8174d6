#!/usr/bin/env python3
"""起航裁定通知 / 异议 / 交班清单 API 的端到端核对脚本（仅用 Python 标准库）。

覆盖任务关键路径：
  A. 名单与观察：倒序补记后实时重新起航判定随之变化；观察须挂在列船。
  B. 通知签发：判定与所据观察同事务冻结；更正名单/观察、另发通知后，
     旧通知内容与申请期限照旧（不可变）。
  C. 异议受理：凭通知号提交、按服务端时钟的 20 分钟窗口（严格小于）、
     每号只收一单；更正后仍可凭旧通知在期限内申请。
  D. 裁判办结：凭申请号查原通知、办结、重复办结 409。
  E. 交班清单：开单快照待办按受理顺序编号、分批返回；中途办结仍留原清单、
     最新待办另开新清单；清单与申请持久化。
  F. 并发：多线程同时签发/申请/办结/开清单，无 5xx、每通知至多一单。
  G. 元信息：/health、/api/time、/docs、/openapi.json。

用法：
  python3 scripts/verify_flow.py                # 默认 http://127.0.0.1:8000 全量
  MODE=expiry python3 scripts/verify_flow.py    # 窗口超时路径（需短窗口服务端）
  BASE_URL=http://host:8000 python3 scripts/verify_flow.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error, request

BASE = (
    os.environ.get("BASE_URL")
    or (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")
).rstrip("/")
MODE = os.environ.get("MODE", "full")  # full | expiry
UTC = timezone.utc
REPORT_PATH = Path(__file__).resolve().parent / "verify-report.json"

results: list[dict] = []
_failures = 0


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _failures
    results.append({"name": name, "ok": bool(cond), "detail": detail})
    if not cond:
        _failures += 1
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  ::  {detail}" if detail else ""))
    return bool(cond)


def call(method: str, path: str, body=None, timeout: int = 30):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = request.Request(url, data=data, headers=headers, method=method)
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"_raw": raw}
    except Exception as exc:  # 连接失败等
        return 0, {"_transport_error": f"{type(exc).__name__}: {exc}"}


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def wait_health(attempts: int = 60) -> bool:
    for _ in range(attempts):
        status, _ = call("GET", "/health", timeout=5)
        if status == 200:
            return True
        time.sleep(1)
    return False


def call_raw(method: str, path: str, timeout: int = 30) -> tuple[int, str]:
    """取回原始文本响应用于 HTML 页面核对。"""
    req = request.Request(BASE + path, method=method, headers={"Accept": "*/*"})
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def err_code(payload: dict) -> str | None:
    return (payload.get("error") or {}).get("code")


# ======================================================================
# 场景 H：窗口超时拒绝（短窗口服务端专用，独立于全量场景）
# ======================================================================

def run_expiry() -> None:
    print("\n=== 场景 H：受理窗口超时拒绝（短窗口服务端） ===")
    call("POST", "/api/admin/reset")
    st, body = call("GET", "/api/time")
    window = body["application_window_seconds"]
    check("H0 服务端窗口已缩短为测试值", window <= 5, f"window={window}s")

    call("POST", "/api/recall/boats", {"boat_id": "H-1"})
    t0 = datetime.now(UTC)
    call("POST", "/api/observations",
         {"boat_id": "H-1", "kind": "return", "observed_at": iso(t0 + timedelta(seconds=10))})
    call("POST", "/api/observations",
         {"boat_id": "H-1", "kind": "outward", "observed_at": iso(t0 + timedelta(seconds=20))})
    st, body = call("POST", "/api/notices", {"boat_id": "H-1"})
    notice = body["notices"][0]
    nid = notice["id"]
    check("H1 签发通知成功", st == 201 and nid.startswith("ntc_"))

    print(f"    等待窗口超时（{window + 1}s）...")
    time.sleep(window + 1.0)

    st, body = call("POST", "/api/applications",
                    {"notice_id": nid, "statement": "窗口外申请", "submitted_by": "H-team"})
    check("H2 满窗口后申请被 409 拒绝", st == 409 and err_code(body) == "APPLICATION_WINDOW_CLOSED",
          f"status={st} code={err_code(body)}")
    detail = (body.get("error") or {}).get("details") or {}
    check("H3 拒绝详情含 elapsed/window/deadline",
          detail.get("window_seconds") == window and detail.get("elapsed_seconds", 0) >= window)
    st, body = call("GET", "/api/applications?status=open")
    check("H4 被拒申请未入库（无 open 申请）", st == 200 and body["count"] == 0)


# ======================================================================
# 全量场景 A-G
# ======================================================================

def run_full() -> None:
    # ------------------------------------------------------------ 复位
    st, _ = call("POST", "/api/admin/reset")
    check("Z0 复位成功", st == 200)

    # ------------------------------------------------ A. 名单与观察
    print("\n=== 场景 A：名单/观察登记与实时重新起航判定 ===")
    for bid in ("A-1", "A-2", "A-3"):
        st, body = call("POST", "/api/recall/boats", {"boat_id": bid})
        check(f"A1 登记抢线船 {bid}", st == 201 and body["boat"]["boat_id"] == bid)
    st, body = call("POST", "/api/recall/boats", {"boat_id": "A-1"})
    check("A1b 重复登记幂等（不新增、仍返回同一船）",
          st in (200, 201) and body["boat"]["boat_id"] == "A-1"
          and body["boat"]["removed_at"] is None)
    st, body = call("GET", "/api/recall/list")
    check("A1b2 名单仍只有 3 艘（幂等未产生重复行）", body["count"] == 3)
    st, body = call("POST", "/api/observations",
                    {"boat_id": "GHOST", "kind": "return", "observed_at": iso(datetime.now(UTC))})
    check("A1c 给不在列的船登记观察 -> 404", st == 404 and err_code(body) == "BOAT_NOT_IN_LIST")

    t0 = datetime.now(UTC) - timedelta(seconds=30)
    # A-1：倒序补记——先登 outward(+20s)，此时无 return，restart 应为 null
    st, _ = call("POST", "/api/observations",
                 {"boat_id": "A-1", "kind": "outward", "observed_at": iso(t0 + timedelta(seconds=20))})
    check("A2 先登记再次过线", st == 201)
    st, body = call("GET", "/api/scoring/restart-times")
    a1 = next(b for b in body["boats"] if b["boat_id"] == "A-1")
    check("A3 无退回时实时判定 restart=null", a1["restart"] is None)
    # 后补更早的 return(+10s) -> 重启时刻立即确定为 +20s，所据退回 +10s
    st, body = call("POST", "/api/observations",
                    {"boat_id": "A-1", "kind": "return", "observed_at": iso(t0 + timedelta(seconds=10))})
    ret_id = body["observation"]["id"]
    check("A4 倒序补记退回", st == 201)
    st, body = call("GET", "/api/scoring/restart-times")
    a1 = next(b for b in body["boats"] if b["boat_id"] == "A-1")
    # 毫秒精度比较（客户端输入秒级时间，服务端统一毫秒序列化）
    check("A5 倒序补记后重启判定立即确定",
          a1["restart"] is not None
          and abs((parse_ts(a1["restart"]["restart_at"]) - (t0 + timedelta(seconds=20))).total_seconds()) < 1
          and abs((parse_ts(a1["restart"]["return_at"]) - (t0 + timedelta(seconds=10))).total_seconds()) < 1,
          detail=str(a1["restart"]))
    # A-2：只有 outward，不构成重启
    call("POST", "/api/observations",
         {"boat_id": "A-2", "kind": "outward", "observed_at": iso(t0 + timedelta(seconds=15))})
    st, body = call("GET", "/api/scoring/restart-times")
    a2 = next(b for b in body["boats"] if b["boat_id"] == "A-2")
    check("A6 无退回的船 restart=null", a2["restart"] is None)

    # ------------------------------------------------ B. 通知签发与不可变
    print("\n=== 场景 B：通知签发、同事务冻结与更正后旧通知照旧 ===")
    st, body = call("POST", "/api/notices", {"boat_id": "A-1"})
    check("B1 给 A-1 签发通知 201", st == 201 and body["count"] == 1)
    n1 = body["notices"][0]
    check("B2 通知号格式 ntc_", n1["id"].startswith("ntc_"))
    check("B3 通知判定 restarted=true 且含两个所据观察 id",
          n1["restarted"] is True
          and set(n1["basis_observation_ids"]) == {ret_id, n1["outward_observation_id"]}
          and n1["return_observation_id"] == ret_id)
    snap = n1["snapshot"]
    check("B4 快照冻结了当时该船全部观察（2 条）",
          len(snap["observations"]) == 2
          and snap["decision"]["restart"]["restart_at"] == n1["restart_at"])
    st, body = call("GET", "/api/time")
    window_seconds = body["application_window_seconds"]
    check("B5 窗口默认 1200 秒（20 分钟）", window_seconds == 1200, f"window={window_seconds}")
    check("B6 申请期限 = 签发时刻 + 窗口",
          parse_ts(n1["application_deadline"])
          == parse_ts(n1["issued_at"]) + timedelta(seconds=window_seconds))

    # A-2 通知：不构成重启
    st, body = call("POST", "/api/notices", {"boat_id": "A-2"})
    n2 = body["notices"][0]
    check("B6 A-2 通知 restarted=false、无判定观察",
          n2["restarted"] is False and n2["restart_at"] is None and n2["basis_observation_ids"] == [])

    # 全船签发：A-1/A-2/A-3 各再得一份新通知（旧通知保留）
    st, body = call("POST", "/api/notices", {})
    ids_bulk = {n["boat_id"]: n["id"] for n in body["notices"]}
    check("B7 省略 boat_id 面向在列全船签发", st == 201 and body["count"] == 3 and len(ids_bulk) == 3)
    st, body = call("GET", "/api/notices")
    issued = [parse_ts(n["issued_at"]) for n in body["notices"]]
    check("B8 旧通知均保留（共 5 份，按签发时间非降序）",
          body["count"] == 5 and issued == sorted(issued))

    # 更正观察：删除 A-1 的退回 -> 实时判定变为 null
    st, _ = call("DELETE", f"/api/observations/{ret_id}")
    check("B9 软删除退回观察", st == 200)
    st, body = call("GET", "/api/scoring/restart-times")
    a1 = next(b for b in body["boats"] if b["boat_id"] == "A-1")
    check("B10 更正后实时判定变为 restart=null", a1["restart"] is None)
    # 旧通知内容不变
    st, body = call("GET", f"/api/notices/{n1['id']}")
    n1_again = body["notice"]
    check("B11 旧通知判定仍为 restarted=true（不可变）",
          n1_again["restarted"] is True
          and n1_again["restart_at"] == n1["restart_at"]
          and n1_again["return_observation_id"] == ret_id)
    check("B12 旧通知快照仍含被删观察（2 条）", len(n1_again["snapshot"]["observations"]) == 2)
    check("B13 旧通知申请期限不变",
          n1_again["application_deadline"] == n1["application_deadline"]
          and n1_again["issued_at"] == n1["issued_at"])

    # 名单更正：移除 A-3 后不能再给它发通知；再加回可发，旧通知仍在
    st, _ = call("DELETE", "/api/recall/boats/A-3")
    check("B14 更正移除 A-3", st == 200)
    st, body = call("POST", "/api/notices", {"boat_id": "A-3"})
    check("B15 给已移除船签发 -> 404", st == 404 and err_code(body) == "BOAT_NOT_IN_LIST")
    old_a3 = ids_bulk["A-3"]
    st, body = call("GET", f"/api/notices/{old_a3}")
    check("B16 A-3 被移除后其旧通知仍可查", st == 200 and body["notice"]["id"] == old_a3)
    st, _ = call("POST", "/api/recall/boats", {"boat_id": "A-3"})
    check("B17 A-3 重新列入", st == 201)

    # 另发新通知：新通知反映更正后的现状（A-1 现 restart=null），旧通知不动
    st, body = call("POST", "/api/notices", {"boat_id": "A-1"})
    n1_new = body["notices"][0]
    check("B18 另发的新通知反映更正后现状 restarted=false", n1_new["restarted"] is False)
    check("B19 新旧通知是两个不同通知号", n1_new["id"] != n1["id"])
    st, body = call("GET", f"/api/notices/{n1['id']}")
    check("B20 另发后旧通知内容仍照旧",
          body["notice"]["restarted"] is True and body["notice"]["restart_at"] == n1["restart_at"])

    # ------------------------------------------------ C. 异议申请
    print("\n=== 场景 C：异议受理（窗口、每号一单、凭旧通知申请） ===")
    st, body = call("POST", "/api/applications",
                    {"notice_id": "ntc_does_not_exist", "statement": "x"})
    check("C1 不存在的通知号 -> 404", st == 404 and err_code(body) == "NOTICE_NOT_FOUND")

    # 凭「更正前的旧通知」n1 申请——题目指定试项：更正后仍可凭旧通知申请
    st, body = call("POST", "/api/applications",
                    {"notice_id": n1["id"], "statement": "我队认为退回时刻判定有误", "submitted_by": "A-1-team"})
    check("C2 凭旧通知在窗口内申请成功 201", st == 201 and body["application"]["id"].startswith("apn_"))
    app1 = body["application"]
    check("C3 申请状态 open 且锚定旧通知号", app1["status"] == "open" and app1["notice_id"] == n1["id"])
    check("C4 申请响应内嵌原通知（不可变内容）",
          app1["notice"]["id"] == n1["id"] and app1["notice"]["restarted"] is True)
    check("C5 入账时刻不早于通知签发、且未满窗口",
          parse_ts(app1["submitted_at"]) >= parse_ts(n1["issued_at"])
          and (parse_ts(app1["submitted_at"]) - parse_ts(n1["issued_at"])).total_seconds() < window_seconds)

    # 每号只收一单
    st, body = call("POST", "/api/applications",
                    {"notice_id": n1["id"], "statement": "重复申请"})
    check("C6 同通知号第二单 -> 409 且不产生新申请",
          st == 409 and err_code(body) == "APPLICATION_ALREADY_EXISTS")
    st, body = call("GET", "/api/applications")
    check("C7 申请列表仍只有一单", body["count"] == 1 and body["applications"][0]["id"] == app1["id"])

    # 再受理两单，制造待办顺序：n2（A-2）、old_a3（A-3 旧通知）
    st, body = call("POST", "/api/applications",
                    {"notice_id": n2["id"], "statement": "A-2 异议", "submitted_by": "A-2-team"})
    app2 = body["application"]
    check("C8 A-2 申请受理", st == 201 and app2["status"] == "open")
    time.sleep(0.02)
    st, body = call("POST", "/api/applications",
                    {"notice_id": old_a3, "statement": "A-3 异议", "submitted_by": "A-3-team"})
    app3 = body["application"]
    check("C9 A-3 凭旧通知申请受理（移除又加回不影响旧通知期限）", st == 201)
    st, body = call("GET", "/api/applications?status=open")
    open_ids = [a["id"] for a in body["applications"]]
    check("C10  待办按受理顺序返回", open_ids == [app1["id"], app2["id"], app3["id"]], str(open_ids))

    # 新通知 n1_new 没有申请，仍可单独受理（与旧通知互不影响）
    st, body = call("POST", "/api/applications",
                    {"notice_id": n1_new["id"], "statement": "对新通知的异议"})
    app4 = body["application"]
    check("C11 同船另一份新通知可独立申请", st == 201 and app4["notice_id"] == n1_new["id"])

    # ------------------------------------------------ D. 裁判办结
    print("\n=== 场景 D：裁判查原通知与办结 ===")
    st, body = call("GET", f"/api/applications/{app1['id']}")
    check("D1 裁判凭申请号查到申请与原通知",
          st == 200 and body["application"]["notice"]["id"] == n1["id"]
          and body["application"]["notice"]["snapshot"]["decision"]["restarted"] is True)
    st, body = call("GET", "/api/applications/apn_missing")
    check("D2 不存在的申请号 -> 404", st == 404 and err_code(body) == "APPLICATION_NOT_FOUND")
    st, body = call("POST", f"/api/applications/{app1['id']}/close",
                    {"resolution": "upheld", "resolution_note": "录像复核后异议成立", "handled_by": "judge-1"})
    check("D3 办结成功，状态 closed", st == 200 and body["application"]["status"] == "closed"
          and body["application"]["resolution"] == "upheld" and body["application"]["closed_at"])
    st, body = call("POST", f"/api/applications/{app1['id']}/close", {})
    check("D4 重复办结 -> 409", st == 409 and err_code(body) == "APPLICATION_ALREADY_CLOSED")
    st, body = call("GET", "/api/applications?status=closed")
    check("D5 已办结列表含该申请且保留原通知快照",
          body["count"] == 1 and body["applications"][0]["id"] == app1["id"]
          and body["applications"][0]["notice"]["id"] == n1["id"])
    # 空体办结
    st, body = call("POST", f"/api/applications/{app2['id']}/close")
    check("D6 空 body 也可办结（默认 resolution=other）",
          st == 200 and body["application"]["status"] == "closed"
          and body["application"]["resolution"] == "other")

    # ------------------------------------------------ E. 交班清单
    print("\n=== 场景 E：交班清单（快照、分批、办结留痕、另开新单） ===")
    # 当前 open：app3、app4（app1/app2 已办结）。先开第一份清单
    st, sheet1 = call("POST", "/api/handover/sheets", {"note": "白班交夜班"})
    check("E1 开单 201，快照 2 个待办", st == 201 and sheet1["sheet"]["item_count"] == 2)
    sheet1_id = sheet1["sheet"]["id"]
    check("E2 首批按受理顺序编号 app3=1, app4=2",
          [i["application_id"] for i in sheet1["items"]] == [app3["id"], app4["id"]]
          and [i["seq"] for i in sheet1["items"]] == [1, 2])
    check("E3 清单行带开单时状态快照 open", all(i["status_snapshot"] == "open" for i in sheet1["items"]))

    # 分批返回：limit=1 第一页
    st, page1 = call("GET", f"/api/handover/sheets/{sheet1_id}?limit=1")
    check("E4 分批第一页返回 1 行且给出 next_cursor=1",
          st == 200 and page1["returned"] == 1 and page1["next_cursor"] == 1
          and page1["items"][0]["seq"] == 1)
    st, page2 = call("GET", f"/api/handover/sheets/{sheet1_id}?limit=1&after_seq=1")
    check("E5 第二页接续序号 2，无更多时 next_cursor=null",
          st == 200 and [i["seq"] for i in page2["items"]] == [2] and page2["next_cursor"] is None)
    st, page3 = call("GET", f"/api/handover/sheets/{sheet1_id}?after_seq=2")
    check("E6 越界续查返回空页", page3["returned"] == 0 and page3["items"] == [])

    # 交班期间办结 app3：受理/办结照常，原清单仍保留该申请
    st, _ = call("POST", f"/api/applications/{app3['id']}/close",
                 {"resolution": "rejected", "handled_by": "judge-2"})
    check("E7 交班期间照常办结 app3", st == 200)
    st, body = call("GET", f"/api/handover/sheets/{sheet1_id}")
    items = body["items"]
    row3 = next(i for i in items if i["application_id"] == app3["id"])
    check("E8 已办结申请仍留在原清单（快照行不变）",
          row3["status_snapshot"] == "open" and row3["seq"] == 1)
    check("E9 清单行同时给出实时状态 closed 便于接班核对",
          row3["current_status"] == "closed" and row3["current_resolution"] == "rejected")
    row4 = next(i for i in items if i["application_id"] == app4["id"])
    check("E10 未办结申请实时状态仍为 open", row4["current_status"] == "open")

    # 查最新待办须另开一份清单：只剩 app4
    st, sheet2 = call("POST", "/api/handover/sheets", {"note": "夜班续查"})
    check("E11 另开新清单只含当前待办 1 单",
          st == 201 and sheet2["sheet"]["item_count"] == 1
          and sheet2["items"][0]["application_id"] == app4["id"])
    check("E12 新清单序号重新从 1 开始", sheet2["items"][0]["seq"] == 1)
    st, body = call("GET", "/api/handover/sheets")
    check("E13 清单列表保留两份（最近在前）",
          body["count"] == 2 and body["sheets"][0]["id"] == sheet2["sheet"]["id"])
    st, body = call("GET", "/api/handover/sheets/sht_missing")
    check("E14 不存在的清单号 -> 404", st == 404 and err_code(body) == "SHEET_NOT_FOUND")

    # 空待办也可开单（空清单）
    call("POST", f"/api/applications/{app4['id']}/close", {})
    st, body = call("POST", "/api/handover/sheets", {})
    check("E15 无待办时开单得到空清单", st == 201 and body["sheet"]["item_count"] == 0 and body["items"] == [])

    # ------------------------------------------------ F. 并发
    print("\n=== 场景 F：并发下每通知号至多一单、无 5xx ===")
    call("POST", "/api/recall/boats", {"boat_id": "F-1"})
    tf = datetime.now(UTC)
    call("POST", "/api/observations",
         {"boat_id": "F-1", "kind": "return", "observed_at": iso(tf + timedelta(seconds=5))})
    call("POST", "/api/observations",
         {"boat_id": "F-1", "kind": "outward", "observed_at": iso(tf + timedelta(seconds=8))})
    st, body = call("POST", "/api/notices", {"boat_id": "F-1"})
    fnid = body["notices"][0]["id"]

    errors_status: list[int] = []

    def submit(_: int) -> None:
        st, _ = call("POST", "/api/applications",
                     {"notice_id": fnid, "statement": f"并发申请 {_}", "submitted_by": f"t{_}"})
        errors_status.append(st)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(submit, range(8)))
    check("F1 并发申请状态码仅 201/409，无传输错误与 5xx",
          all(s in (201, 409) for s in errors_status), str(sorted(errors_status)))
    check("F2 同一通知号并发下恰好受理一单", errors_status.count(201) == 1)
    st, body = call("GET", "/api/applications")
    check("F3 该通知号在库中只有一条申请",
          sum(1 for a in body["applications"] if a["notice_id"] == fnid) == 1)

    # 并发办结同一条申请：恰好一次 200
    f_app = next(a for a in body["applications"] if a["notice_id"] == fnid)
    close_status: list[int] = []

    def close_it(_: int) -> None:
        st, _ = call("POST", f"/api/applications/{f_app['id']}/close", {})
        close_status.append(st)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(close_it, range(6)))
    check("F4 并发办结恰好一次成功，其余 409",
          close_status.count(200) == 1 and all(s in (200, 409) for s in close_status),
          str(sorted(close_status)))

    # 并发开清单不串号、不报错
    sheet_status: list[int] = []

    def open_sheet(_: int) -> None:
        st, _ = call("POST", "/api/handover/sheets", {"note": f"并发清单 {_}"})
        sheet_status.append(st)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(open_sheet, range(4)))
    check("F5 并发开清单全部 201", sheet_status == [201] * 4, str(sheet_status))

    # ------------------------------------------------ G. 元信息
    print("\n=== 场景 G：元信息与文档 ===")
    st, body = call("GET", "/health")
    check("G1 /health 200 且带 server_time", st == 200 and bool(body.get("server_time")))
    st, body = call("GET", "/api/time")
    check("G2 /api/time 带窗口秒数", st == 200 and body["application_window_seconds"] == 1200)
    st, html = call_raw("GET", "/docs")
    check("G3 /docs 可打开（Swagger UI HTML）", st == 200 and "swagger" in html.lower())
    st, body = call("GET", "/openapi.json")
    paths = body.get("paths", {})
    expected_paths = {
        "/health", "/api/time", "/api/race", "/api/race/start", "/api/admin/reset",
        "/api/recall/list", "/api/recall/boats", "/api/recall/boats/{boat_id}",
        "/api/observations", "/api/observations/{obs_id}",
        "/api/scoring/restart-times",
        "/api/notices", "/api/notices/{notice_id}",
        "/api/applications", "/api/applications/{app_id}",
        "/api/applications/{app_id}/close",
        "/api/handover/sheets", "/api/handover/sheets/{sheet_id}",
    }
    missing = expected_paths - set(paths)
    check("G4 OpenAPI 含全部预期路径", not missing, f"missing={sorted(missing)}")


def main() -> int:
    if not wait_health():
        print(f"服务 {BASE} 不可达，放弃核对")
        return 2
    started = time.time()
    if MODE == "expiry":
        run_expiry()
    else:
        run_full()
    report = {
        "base_url": BASE,
        "mode": MODE,
        "total": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "failed": _failures,
        "elapsed_seconds": round(time.time() - started, 3),
        "results": results,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n==== {report['passed']} PASS / {report['failed']} FAIL "
          f"（共 {report['total']} 项，{report['elapsed_seconds']}s）；报告 {REPORT_PATH}")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
