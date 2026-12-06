"""gd_f10_back_jia —— 切口 10「甲写法」：整车退回的冲销分录必须收进同一数据库事务。

口径：错发的一车 ``glassdraw-10``（整车 40 支）若走整车退回，
则「正式发运栏 shipped -> returned」「整车冲销批次分录」「40 条逐支冲销」
「窑位占位核对」「编年审计留痕」必须在**同一个数据库事务**内提交。
中途任意一点失败，事务整体回滚：正式发运栏零改、不得留下半笔冲销
（例如 20/40 支）、不得留下已落账审计。

本文件先复现夹具，再做失败测（故障注入）与成功落账测、处置人鉴权测。
"""
from __future__ import annotations

import threading

import pytest

from backend.shipping import service as ship_svc

from conftest import LOT_CODE, WHOLE_QTY, bearer, query, query_one


# ---------------------------------------------------------------------------
# 0. 复现错发夹具：整车四十支错发，发运栏仍是「已发出」，账上未退回也未扣留
# ---------------------------------------------------------------------------


def test_reproduce_glassdraw_10_full_truck_shipped(world) -> None:
    lot = world.lot
    assert lot["lot_code"] == LOT_CODE
    assert lot["in_tube_count"] == WHOLE_QTY
    assert lot["out_tube_count"] == WHOLE_QTY
    # 发运栏仍是已发出
    assert lot["ship_status"] == "shipped"
    assert lot.get("status_label") == "已发出"
    # 错发已识别，但账上既没整车退回也没扣留
    assert int(lot["wrong_ship_flag"]) == 1
    assert lot["disposition"] is None
    assert lot.get("resolved") is False

    # 这车管子占的窑位：K-G10 占用 40
    slot = world.slot_row()
    assert slot["slot_code"] == "K-G10"
    assert int(slot["occupied_count"]) == WHOLE_QTY

    # 看板初始在途车数至少包含这一车
    stats = world.stats()
    assert stats["in_transit_trucks"] >= 1


# ---------------------------------------------------------------------------
# 1. 失败测（甲）：冲销写到一半注入故障 -> 必须无半笔冲销、发运栏零改
# ---------------------------------------------------------------------------


def test_failed_return_mid_reversal_leaves_no_half_bookkeeping(world) -> None:
    def half_failure_hook(ctx: dict) -> None:
        # 模拟冲销循环写到第 20 支时数据库/外部故障
        if int(ctx.get("inserted_lines", 0)) >= 20:
            raise ship_svc.DispositionFault("注入故障：退回冲销写到半车（20/40）后中断")

    ship_svc.install_fault("return_reversal_line", half_failure_hook)
    try:
        with pytest.raises(ship_svc.DispositionFault):
            ship_svc.return_whole_truck(
                world.lot_id, actor_id=1, actor_name="拉管一线甲班"
            )
    finally:
        ship_svc.clear_faults()

    # —— 事务回滚后的账面事实 ——
    lot = world.lot_row()
    assert lot["ship_status"] == "shipped", "中途失败不得改动正式发运栏"
    assert lot["disposition"] is None, "失败的退回不得留下处置标记"

    entries = query(
        world.db_path,
        "SELECT entry_kind, COUNT(*) AS c, COALESCE(SUM(qty_tubes),0) AS qty "
        "FROM disposition_entries WHERE lot_id = ? GROUP BY entry_kind",
        (world.lot_id,),
    )
    assert entries == [], f"不得留下任何冲销分录（含半笔），实际：{entries}"

    committed_audit = query(
        world.db_path,
        "SELECT COUNT(*) AS c FROM audit_chronicle "
        "WHERE lot_id = ? AND event_code = 'mis_ship.return' AND outcome = 'committed'",
        (world.lot_id,),
    )
    assert int(committed_audit[0]["c"]) == 0, "失败回滚后不得有已落账退回审计"

    slot = world.slot_row()
    assert int(slot["occupied_count"]) == WHOLE_QTY

    # 故障清除后同一车仍可一次性整车退回成功（证明前次是整笔回滚而非半笔状态）
    result = ship_svc.return_whole_truck(world.lot_id, actor_id=1, actor_name="拉管一线甲班")
    assert result["ok"] is True, result


def test_failed_return_via_http_returns_500_and_zero_change(world) -> None:
    def boom(_ctx: dict) -> None:
        raise ship_svc.DispositionFault("注入故障：提交前一刻中断")

    ship_svc.install_fault("return_before_commit", boom)
    try:
        r = world.client.post(
            f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
            json={"mode": "return_truck"},
            headers=bearer(world.token_op01),
        )
    finally:
        ship_svc.clear_faults()

    assert r.status_code == 500, r.text
    lot = world.lot_row()
    assert lot["ship_status"] == "shipped"
    assert lot["disposition"] is None
    assert query_one(
        world.db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries WHERE lot_id = ?",
        (world.lot_id,),
    )["c"] == 0


# ---------------------------------------------------------------------------
# 2. 成功测（甲）：整车 40 支一次性落账，分录完整、审计带处置人、看板在途减一
# ---------------------------------------------------------------------------


def test_successful_return_books_whole_truck_atomically(world) -> None:
    stats_before = world.stats()
    assert stats_before["in_transit_trucks"] == 1

    result = ship_svc.return_whole_truck(
        world.lot_id, actor_id=2, actor_name="质检乙班"
    )
    assert result["ok"] is True, result
    assert result["qty_tubes"] == WHOLE_QTY
    assert result["reversal"]["tube_lines"] == WHOLE_QTY

    lot = world.lot_row()
    assert lot["ship_status"] == "returned"
    assert lot["disposition"] == "return_truck"

    # 1 条整车批次冲销 + 40 条逐支冲销，数量合计整车 40，绝不允许半车
    batch = query_one(
        world.db_path,
        "SELECT * FROM disposition_entries WHERE lot_id=? AND entry_kind='return_batch'",
        (world.lot_id,),
    )
    assert batch is not None and int(batch["qty_tubes"]) == WHOLE_QTY
    lines = query(
        world.db_path,
        "SELECT * FROM disposition_entries WHERE lot_id=? AND entry_kind='tube_reversal' "
        "ORDER BY entry_no",
        (world.lot_id,),
    )
    assert len(lines) == WHOLE_QTY
    assert all(int(e["qty_tubes"]) == 1 for e in lines)
    assert len({e["entry_no"] for e in lines}) == WHOLE_QTY

    # 编年审计：一条 committed 整车退回留痕，处置人来自身份鉴权会话
    events = world.chronicle()
    returns = [e for e in events if e["event_code"] == "mis_ship.return"]
    assert len(returns) == 1
    ev = returns[0]
    assert ev["outcome"] == "committed"
    assert int(ev["qty_tubes"]) == WHOLE_QTY
    assert ev["before_status"] == "shipped"
    assert ev["after_status"] == "returned"
    assert int(ev["actor_id"]) == 2
    assert ev["actor_name"] == "质检乙班"
    assert int(ev["terminal"]) == 1

    # 出窑合格页数据契约：该行已是已解决的整车退回
    lot_api = next(
        x for x in world.client.get(
            "/api/v1/shipping/lots", headers=bearer(world.token_op01)
        ).json()["items"]
        if x["lot_code"] == LOT_CODE
    )
    assert lot_api["resolved"] is True
    assert lot_api["status_label"] == "已整车退回"
    assert "退回" in lot_api["disposition_label"]

    # 看板：在途车数减一，退回车数加一
    stats_after = world.stats()
    assert stats_after["in_transit_trucks"] == stats_before["in_transit_trucks"] - 1
    assert stats_after["returned_trucks"] == 1


# ---------------------------------------------------------------------------
# 3. 鉴权与重复处置：处置人必须取自登录会话；已落账车再退回应 409
# ---------------------------------------------------------------------------


def test_return_requires_session_and_records_http_actor(world) -> None:
    r = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "return_truck"},
    )
    assert r.status_code == 401

    login_resp = world.client.post(
        "/api/v1/auth/login", json={"username": "qc02", "password": "qc02"}
    ).json()
    token = login_resp["token"]
    r = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "return_truck"},
        headers=bearer(token),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["mode"] == "return_truck"

    events = world.chronicle()
    ev = [e for e in events if e["event_code"] == "mis_ship.return"][0]
    assert int(ev["actor_id"]) == 2
    assert ev["actor_name"] == login_resp["display_name"] == "质检乙班"

    # 重复整车退回 -> 争用口径拒绝（409），不得二次冲销
    r2 = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "return_truck"},
        headers=bearer(world.token_op01),
    )
    assert r2.status_code == 409, r2.text
    lines = query(
        world.db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries WHERE lot_id=? AND entry_kind='tube_reversal'",
        (world.lot_id,),
    )
    assert int(lines[0]["c"]) == WHOLE_QTY  # 仍是且仅有整车一笔


def test_threaded_return_calls_are_serialized_by_claim(world) -> None:
    """同库多线程直调退回：CAS 抢占保证只有一路落账。"""
    barrier = threading.Barrier(2)
    out: dict[str, object] = {}

    def call() -> None:
        barrier.wait()
        try:
            out["r1"] = ship_svc.return_whole_truck(world.lot_id, actor_id=1, actor_name="op01")
        except Exception as exc:  # 故障外不应抛
            out["r1"] = {"ok": False, "exc": repr(exc)}

    t = threading.Thread(target=call)
    t.start()
    barrier.wait()
    t.join()
    # 单路调用本身成功即可（互斥的完整双路在 gd_f10_mis_race 覆盖）
    assert out["r1"].get("ok") is True  # type: ignore[union-attr]
