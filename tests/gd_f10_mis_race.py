"""gd_f10_mis_race —— 切口 10 争用失败测：退回与扣留两路同时提交。

核心口径：错发的一车 glassdraw-10（40 支）要么**整车退回落账**，
要么**整车进扣留**，不能拆成两半各写一处，更不能两路都被写成「已处理」。

本文件覆盖：
1. 服务层多轮真实线程争用（每轮全新库 + Barrier 同时发起）；
2. HTTP 层 TestClient 双线程并发双请求（两个不同处置人令牌）；
3. 终态不变量：恰好一路成功、另一路 409/冲突留痕；
   冲销分录与影子匣数量互斥且合计整车 40；编年审计只有一条胜出终态。

真实 HTTP 双请求脚本见仓库根 ``race_gd_f10_mis.py``（起 uvicorn + httpx 并发）。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from backend.shipping import service as ship_svc

from conftest import LOT_CODE, WHOLE_QTY, bearer, query, query_one


def _assert_single_whole_truck_outcome(db_path: Path, lot_id: int) -> dict:
    """对争用后的库做口径校验，返回胜出通道信息。"""
    lot = query_one(db_path, "SELECT * FROM ship_lots WHERE id=?", (lot_id,))
    assert lot is not None
    channel = lot["disposition"]
    assert channel in ("return_truck", "shadow_hold"), f"终态通道非法：{channel!r}"

    ret_lines = query_one(
        db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries "
        "WHERE lot_id=? AND entry_kind='tube_reversal'",
        (lot_id,),
    )["c"]
    ret_batch = query_one(
        db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries "
        "WHERE lot_id=? AND entry_kind='return_batch'",
        (lot_id,),
    )["c"]
    shadow_rows = query(db_path, "SELECT * FROM shadow_holds WHERE lot_id=?", (lot_id,))
    promote_rows = query_one(
        db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries "
        "WHERE lot_id=? AND entry_kind='hold_promotion'",
        (lot_id,),
    )["c"]
    ret_audit = query_one(
        db_path,
        "SELECT COUNT(*) AS c FROM audit_chronicle "
        "WHERE lot_id=? AND event_code='mis_ship.return' AND outcome='committed'",
        (lot_id,),
    )["c"]
    shadow_audit = query_one(
        db_path,
        "SELECT COUNT(*) AS c FROM audit_chronicle "
        "WHERE lot_id=? AND event_code='mis_ship.shadow_intake' AND outcome='committed'",
        (lot_id,),
    )["c"]
    denied = query(
        db_path,
        "SELECT * FROM audit_chronicle WHERE lot_id=? AND outcome='denied'",
        (lot_id,),
    )

    if channel == "return_truck":
        assert lot["ship_status"] == "returned"
        assert ret_lines == WHOLE_QTY, f"退回必须整车 {WHOLE_QTY} 条逐支冲销，实际 {ret_lines}"
        assert ret_batch == 1
        assert len(shadow_rows) == 0, "退回胜出时不得存在影子扣留记录"
        assert promote_rows == 0
        assert ret_audit == 1
        assert shadow_audit == 0
        winner_actor = query_one(
            db_path,
            "SELECT actor_id, actor_name FROM audit_chronicle "
            "WHERE lot_id=? AND event_code='mis_ship.return' AND outcome='committed'",
            (lot_id,),
        )
    else:  # shadow_hold 胜出（影子入库，尚未确认升正）
        assert lot["ship_status"] == "shipped", "影子阶段发运栏必须零改"
        assert len(shadow_rows) == 1
        assert int(shadow_rows[0]["qty_tubes"]) == WHOLE_QTY
        assert shadow_rows[0]["stage"] == "shadow"
        assert ret_lines == 0, "扣留胜出时不得有任何退回冲销"
        assert ret_batch == 0
        assert promote_rows == 0
        assert shadow_audit == 1
        assert ret_audit == 0
        winner_actor = query_one(
            db_path,
            "SELECT actor_id, actor_name FROM audit_chronicle "
            "WHERE lot_id=? AND event_code='mis_ship.shadow_intake' AND outcome='committed'",
            (lot_id,),
        )

    # 败路必须在编年审计里留下 denied 争用留痕（处置人可追溯），但不得写成 committed
    assert len(denied) >= 1, "争用败路必须留 denied 审计"
    for d in denied:
        assert d["outcome"] == "denied"
        assert int(d["qty_tubes"]) == WHOLE_QTY
        assert d["actor_id"] in (1, 2)

    # 数量口径：任何时刻整车 40 支只在一个通道被记账
    booked = query_one(
        db_path,
        "SELECT COALESCE(SUM(qty_tubes),0) AS q FROM disposition_entries "
        "WHERE lot_id=? AND entry_kind IN ('return_batch','shadow_intake','hold_promotion')",
        (lot_id,),
    )["q"]
    assert int(booked) == WHOLE_QTY, f"整车记账量必须恰好 {WHOLE_QTY}，实际 {booked}"

    return {"channel": channel, "winner_actor": winner_actor, "denied": len(denied)}


def _service_race_once(lot_id: int) -> dict:
    barrier = threading.Barrier(2)
    outcomes: dict[str, dict] = {}

    def do_return() -> None:
        barrier.wait()
        outcomes["return"] = ship_svc.return_whole_truck(
            lot_id, actor_id=1, actor_name="op01"
        )

    def do_hold() -> None:
        barrier.wait()
        outcomes["hold"] = ship_svc.open_shadow_hold(
            lot_id, actor_id=2, actor_name="qc02"
        )

    t_ret = threading.Thread(target=do_return, name="race-return")
    t_hold = threading.Thread(target=do_hold, name="race-hold")
    t_ret.start()
    t_hold.start()
    t_ret.join(timeout=30)
    t_hold.join(timeout=30)
    assert not t_ret.is_alive() and not t_hold.is_alive(), "争用线程超时"
    return outcomes


def test_service_layer_race_many_rounds_never_double_processed(fresh_round_db) -> None:
    rounds = 12
    channels = {"return_truck": 0, "shadow_hold": 0}
    for i in range(rounds):
        db_path = fresh_round_db(f"race_round_{i:02d}.db")
        lot = query_one(db_path, "SELECT id FROM ship_lots WHERE lot_code=?", (LOT_CODE,))
        lot_id = int(lot["id"])

        outcomes = _service_race_once(lot_id)
        r_ok = bool(outcomes["return"].get("ok"))
        h_ok = bool(outcomes["hold"].get("ok"))
        assert r_ok ^ h_ok, f"第 {i} 轮必须恰好一路成功：{outcomes}"

        verdict = _assert_single_whole_truck_outcome(db_path, lot_id)
        channels[verdict["channel"]] += 1

    # 两种胜出方向在多轮中都应出现过（证明测试确实打到了真实交错，而非单侧恒赢）
    assert channels["return_truck"] >= 1, channels
    assert channels["shadow_hold"] >= 1, channels


def test_http_layer_concurrent_dual_requests_one_wins(world) -> None:
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def fire(mode: str, token: str, who: str) -> None:
        barrier.wait()
        r = world.client.post(
            f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
            json={"mode": mode},
            headers=bearer(token),
        )
        try:
            body = r.json()
        except Exception:
            body = r.text
        results.append({"who": who, "mode": mode, "status": r.status_code, "body": body})

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(fire, "return_truck", world.token_op01, "op01-退回")
        f2 = pool.submit(fire, "shadow_hold", world.token_qc02, "qc02-扣留")
        f1.result(timeout=30)
        f2.result(timeout=30)

    assert len(results) == 2
    statuses = sorted(r["status"] for r in results)
    assert statuses == [200, 409], results
    winners = [r for r in results if r["status"] == 200]
    losers = [r for r in results if r["status"] == 409]
    assert len(winners) == 1 and len(losers) == 1
    loser_body = losers[0]["body"]
    assert loser_body.get("detail", {}).get("code") == "ALREADY_DISPOSITIONED" or \
        (isinstance(loser_body.get("detail"), str) and "处置" in loser_body["detail"])

    verdict = _assert_single_whole_truck_outcome(world.db_path, world.lot_id)
    # HTTP 两路使用了不同处置人；胜出审计的处置人必须与胜出请求令牌对应
    if verdict["channel"] == "return_truck":
        assert int(verdict["winner_actor"]["actor_id"]) == 1
    else:
        assert int(verdict["winner_actor"]["actor_id"]) == 2

    # 看板口径与终态一致：退回胜 -> 在途 0/退回 1；影子胜 -> 在途仍 1/影子待确认 1
    stats = world.stats()
    if verdict["channel"] == "return_truck":
        assert stats["in_transit_trucks"] == 0
        assert stats["returned_trucks"] == 1
    else:
        assert stats["in_transit_trucks"] == 1
        assert stats["shadow_pending_trucks"] == 1
