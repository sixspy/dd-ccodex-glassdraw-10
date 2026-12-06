#!/usr/bin/env python3
"""race_gd_f10_mis.py —— glassdraw-10 错发争用：并发双请求同时提交「退回」与「扣留」。

用法（项目虚拟环境）：
    .venv/bin/python race_gd_f10_mis.py

脚本会：
  1. 用独立库 data/race_gd_f10.db 启动真实 uvicorn（127.0.0.1:13419）；
  2. 分别以 op01（退回）、qc02（扣留）登录，两个线程在同一屏障后同时发 POST；
  3. 校验口径：恰好一路 200、另一路 409；整车 40 支只落在退回冲销或影子匣一处，
     绝不拆成两半；编年审计有一条胜出 committed 留痕与至少一条败方 denied 留痕，
     且处置人分别来自两个登录会话；
  4. 打印中文争用报告，全部成立退出码 0，否则 1。

这是 ``tests/gd_f10_mis_race.py`` 的真实 HTTP 并发伴侣脚本。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("GD_RACE_DB", str(ROOT / "data" / "race_gd_f10.db")))
PORT = int(os.environ.get("GD_RACE_PORT", "13419"))
BASE_URL = f"http://127.0.0.1:{PORT}"
LOT_CODE = "glassdraw-10"
WHOLE_QTY = 40

# 必须在导入 backend.config 之前设定库路径
os.environ["GLASSDRAW_DB"] = str(DB_PATH)

for suffix in ("", "-wal", "-shm"):
    p = Path(str(DB_PATH) + suffix)
    if p.exists():
        p.unlink()

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from backend.db.connection import init_database  # noqa: E402
from backend.main import app  # noqa: E402


def _wait_health(timeout_s: float = 25.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = httpx.get(f"{BASE_URL}/api/health", timeout=1.0)
            if r.status_code == 200 and r.json().get("status") == "ok":
                return True
        except Exception:
            time.sleep(0.2)
    return False


def _db_query(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def main() -> int:
    init_database(force_seed=True)

    config = uvicorn.Config(
        app, host="127.0.0.1", port=PORT, log_level="error", access_log=False
    )
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, name="race-uvicorn", daemon=True)
    server_thread.start()

    if not _wait_health():
        print("✗ 争用脚本：uvicorn 未能在时限内就绪")
        server.should_exit = True
        return 2

    failures: list[str] = []
    report: list[str] = []

    try:
        with httpx.Client(base_url=BASE_URL, timeout=10.0) as bootstrap:
            tok_return = bootstrap.post(
                "/api/v1/auth/login", json={"username": "op01", "password": "op01"}
            ).json()["token"]
            tok_hold = bootstrap.post(
                "/api/v1/auth/login", json={"username": "qc02", "password": "qc02"}
            ).json()["token"]
            lots = bootstrap.get(
                "/api/v1/shipping/lots", headers={"Authorization": f"Bearer {tok_return}"}
            ).json()["items"]
            lot = next((x for x in lots if x["lot_code"] == LOT_CODE), None)
            if lot is None:
                print(f"✗ 复现夹具缺失：{LOT_CODE} 不在种子库中")
                return 2
            lot_id = int(lot["id"])
            report.append(f"夹具 {LOT_CODE} id={lot_id} 整车 {lot['in_tube_count']} 支，"
                          f"起始发运栏={lot['ship_status']}（{lot.get('status_label')}）")

        barrier = threading.Barrier(2)
        results: list[dict[str, Any]] = []

        def fire(mode: str, token: str, who: str) -> dict[str, Any]:
            # 每个线程独立 client，避免共享连接池；屏障保证两请求同一刻发出
            barrier.wait()
            with httpx.Client(base_url=BASE_URL, timeout=15.0) as http:
                r = http.post(
                    f"/api/v1/shipping/lots/{lot_id}/wrong-ship",
                    json={"mode": mode},
                    headers={"Authorization": f"Bearer {token}"},
                )
                try:
                    body = r.json()
                except Exception:
                    body = r.text
                return {"who": who, "mode": mode, "status": r.status_code, "body": body}

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_ret = pool.submit(fire, "return_truck", tok_return, "op01→整车退回")
            fut_hold = pool.submit(fire, "shadow_hold", tok_hold, "qc02→影子扣留")
            results = [fut_ret.result(), fut_hold.result()]

        for r in results:
            report.append(f"并发请求 {r['who']} [{r['mode']}] -> HTTP {r['status']}")

        statuses = sorted(r["status"] for r in results)
        if statuses != [200, 409]:
            failures.append(f"两路并发必须恰好一路 200、一路 409，实际状态码 {statuses}；"
                             f"响应 {results}")

        winner = next((r for r in results if r["status"] == 200), None)
        loser = next((r for r in results if r["status"] == 409), None)
        if winner is None:
            failures.append("没有任何一路成功")
        if loser is not None:
            detail = loser["body"].get("detail") if isinstance(loser["body"], dict) else loser["body"]
            report.append(f"败路被拒：{detail}")

        lot_row = _db_query("SELECT * FROM ship_lots WHERE id=?", (lot_id,))[0]
        channel = lot_row["disposition"]
        report.append(f"终态：ship_status={lot_row['ship_status']} disposition={channel}")

        ret_lines = _db_query(
            "SELECT COUNT(*) AS c FROM disposition_entries "
            "WHERE lot_id=? AND entry_kind='tube_reversal'",
            (lot_id,),
        )[0]["c"]
        shadow_rows = _db_query("SELECT * FROM shadow_holds WHERE lot_id=?", (lot_id,))
        ret_audit = _db_query(
            "SELECT actor_id, actor_name, outcome FROM audit_chronicle "
            "WHERE lot_id=? AND event_code='mis_ship.return' AND outcome='committed'",
            (lot_id,),
        )
        shadow_audit = _db_query(
            "SELECT actor_id, actor_name, outcome FROM audit_chronicle "
            "WHERE lot_id=? AND event_code='mis_ship.shadow_intake' AND outcome='committed'",
            (lot_id,),
        )
        denied = _db_query(
            "SELECT actor_id, actor_name, event_code FROM audit_chronicle "
            "WHERE lot_id=? AND outcome='denied'",
            (lot_id,),
        )
        report.append(f"冲销逐支分录={ret_lines}；影子匣记录={len(shadow_rows)}；"
                      f"退回审计={len(ret_audit)}；影子审计={len(shadow_audit)}；"
                      f"败方 denied 留痕={len(denied)}")

        if channel == "return_truck":
            if lot_row["ship_status"] != "returned":
                failures.append("退回胜出但发运栏不是 returned")
            if ret_lines != WHOLE_QTY:
                failures.append(f"退回必须留下整车 {WHOLE_QTY} 条逐支冲销，实际 {ret_lines}（半车冲销冒充整车）")
            if shadow_rows:
                failures.append(f"退回胜出却同时存在影子扣留记录 {len(shadow_rows)} 条（两路混用/拆分）")
            if len(ret_audit) != 1:
                failures.append("退回胜出但 committed 退回审计不是恰好 1 条（双写）")
            if ret_audit and int(ret_audit[0]["actor_id"]) != 1:
                failures.append(f"退回处置人应为 op01(id=1)，实际 {ret_audit[0]}")
            if winner is not None and winner["mode"] != "return_truck":
                failures.append("HTTP 200 胜出方与库内通道不一致")
        elif channel == "shadow_hold":
            if lot_row["ship_status"] != "shipped":
                failures.append("影子扣留阶段正式发运栏必须保持 shipped 零改")
            if len(shadow_rows) != 1 or int(shadow_rows[0]["qty_tubes"]) != WHOLE_QTY:
                failures.append("影子匣必须恰好有一条整车 40 支记录")
            if shadow_rows and shadow_rows[0]["stage"] != "shadow":
                failures.append("争用提交的是影子入库，stage 必须为 shadow（确认升正另走 hold-confirm）")
            if ret_lines:
                failures.append(f"扣留胜出却出现 {ret_lines} 条退回冲销（拆分/混用）")
            if len(shadow_audit) != 1:
                failures.append("影子胜出但 committed 影子审计不是恰好 1 条（双写）")
            if shadow_audit and int(shadow_audit[0]["actor_id"]) != 2:
                failures.append(f"扣留处置人应为 qc02(id=2)，实际 {shadow_audit[0]}")
            if winner is not None and winner["mode"] != "shadow_hold":
                failures.append("HTTP 200 胜出方与库内通道不一致")
        else:
            failures.append(f"终态 disposition 非法：{channel!r}（两路都未正确落账）")

        if not denied:
            failures.append("争用败路没有编年 denied 留痕（审计服务缺处置留痕）")
        else:
            report.append("败方留痕：" + "; ".join(
                f"{d['event_code']} by {d['actor_name']}(id={d['actor_id']})" for d in denied
            ))

        # 同一车的整车数量在分录侧合计必须恰好 40，不能两处各写一半
        booked = _db_query(
            "SELECT COALESCE(SUM(qty_tubes),0) AS q FROM disposition_entries "
            "WHERE lot_id=? AND entry_kind IN ('return_batch','shadow_intake','hold_promotion')",
            (lot_id,),
        )[0]["q"]
        if int(booked) != WHOLE_QTY:
            failures.append(f"整车记账量合计必须为 {WHOLE_QTY}，实际 {booked}（疑似拆半）")

    finally:
        server.should_exit = True
        time.sleep(0.3)

    print("\n===== race_gd_f10_mis 争用报告 =====")
    for line in report:
        print("  ·", line)
    if failures:
        print("\n✗ 争用口径校验失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("\n✓ 口径成立：退回与扣留两路同时提交，恰一路整车落账，另一路 409 并留 denied 痕；")
    print("  整车 40 支未拆分、未双写，处置人可追溯。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
