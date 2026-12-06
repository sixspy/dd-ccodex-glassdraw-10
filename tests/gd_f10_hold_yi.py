"""gd_f10_hold_yi —— 切口 10「乙写法」：错发管只进影子扣留匣，确认后才原子升正。

口径：
1. 提交扣留时，整车 40 支**只**进入影子扣留匣（``shadow_holds.stage='shadow'``），
   正式发运栏 ``ship_status`` 保持 ``shipped``（已发出）零改；
   此时出窑合格页只能显示「影子扣留中·待确认」，**不得**把错发显示成已处理完。
2. 只有扣留确认动作在同一事务内把影子记录原子升正为正式扣留态
   （shadow -> confirmed、ship_lots -> held、升正分录、编年留痕一起提交）。
3. 升正中途失败必须整体回滚：页面仍显示待确认，不得假绿。

另含出窑合格页前端契约测试（shipping.js 必须区分影子待确认与已处理）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend.shipping import service as ship_svc

from conftest import ROOT, WHOLE_QTY, bearer, query, query_one

SHIPPING_JS = ROOT / "frontend" / "js" / "views" / "shipping.js"
DASHBOARD_JS = ROOT / "frontend" / "js" / "views" / "dashboard.js"


def _f10_row(client, token):
    items = client.get("/api/v1/shipping/lots", headers=bearer(token)).json()["items"]
    return next(x for x in items if x["lot_code"] == "glassdraw-10")


# ---------------------------------------------------------------------------
# 0. 复现：出窑合格页初始看到的是「已发出、未处置」，不是已处理完
# ---------------------------------------------------------------------------


def test_qualification_page_sees_fixture_as_unhandled(world) -> None:
    row = _f10_row(world.client, world.token_op01)
    assert row["ship_status"] == "shipped"
    assert row["resolved"] is False
    assert row["disposition"] is None
    assert "未处置" in row["disposition_label"]
    assert row["status_label"] == "已发出"


# ---------------------------------------------------------------------------
# 1. 影子扣留：只进影子匣，发运栏零改，页面不得显示已处理完
# ---------------------------------------------------------------------------


def test_shadow_hold_intake_is_not_completion(world) -> None:
    stats_before = world.stats()
    assert stats_before["in_transit_trucks"] == 1

    r = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "shadow_hold"},
        headers=bearer(world.token_op01),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["mode"] == "shadow_hold"
    assert int(body["hold"]["qty_tubes"]) == WHOLE_QTY
    assert body["hold"]["stage"] == "shadow"
    assert body["next_action"] == "confirm_hold"

    # 正式发运栏零改：仍是已发出
    lot = world.lot_row()
    assert lot["ship_status"] == "shipped"
    assert lot["disposition"] == "shadow_hold"

    # 影子匣里恰好整车一条，active=1、stage=shadow
    holds = query(world.db_path, "SELECT * FROM shadow_holds WHERE lot_id=?", (world.lot_id,))
    assert len(holds) == 1
    assert int(holds[0]["qty_tubes"]) == WHOLE_QTY
    assert holds[0]["stage"] == "shadow"
    assert int(holds[0]["active"]) == 1
    assert holds[0]["confirmed_at"] is None

    # 影子入库有整车分录，但没有任何退回冲销
    intake = query_one(
        world.db_path,
        "SELECT * FROM disposition_entries WHERE lot_id=? AND entry_kind='shadow_intake'",
        (world.lot_id,),
    )
    assert intake is not None and int(intake["qty_tubes"]) == WHOLE_QTY
    assert query_one(
        world.db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries WHERE lot_id=? AND entry_kind='tube_reversal'",
        (world.lot_id,),
    )["c"] == 0

    # 编年留痕：影子入库是非终态事件（terminal=0），处置人来自会话
    events = world.chronicle()
    shadow_events = [e for e in events if e["event_code"] == "mis_ship.shadow_intake"]
    assert len(shadow_events) == 1
    ev = shadow_events[0]
    assert ev["outcome"] == "committed"
    assert int(ev["terminal"]) == 0
    assert int(ev["actor_id"]) == 1
    assert ev["actor_name"] == "拉管一线甲班" or ev["actor_name"] == "op01"

    # —— 乙口径核心：出窑合格页数据不得把影子扣留显示成已处理完 ——
    page_row = _f10_row(world.client, world.token_op01)
    assert page_row["resolved"] is False
    assert page_row["disposition"] == "shadow_hold"
    assert "影子扣留" in page_row["disposition_label"]
    assert "待确认" in page_row["disposition_label"]
    assert "已处理完" not in page_row["disposition_label"]
    assert page_row["status_label"] == "已发出"  # 发运栏未升正

    # 看板：影子待确认单独计数，在途车数仍含这一车（未正式处置）
    stats = world.stats()
    assert stats["shadow_pending_trucks"] == 1
    assert stats["in_transit_trucks"] == stats_before["in_transit_trucks"] == 1
    assert stats["held_trucks"] == 0


# ---------------------------------------------------------------------------
# 2. 失败测（乙）：确认升正中途失败 -> 回滚，页面仍显示待确认而非已处理完
# ---------------------------------------------------------------------------


def test_failed_promotion_keeps_shadow_pending_on_page(world) -> None:
    r = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "shadow_hold"},
        headers=bearer(world.token_qc02),
    )
    assert r.status_code == 200, r.text

    def promote_boom(_ctx: dict) -> None:
        raise ship_svc.DispositionFault("注入故障：扣留升正事务在更新发运栏后中断")

    ship_svc.install_fault("hold_promote_after_lot_update", promote_boom)
    try:
        with pytest.raises(ship_svc.DispositionFault):
            ship_svc.confirm_shadow_hold(world.lot_id, actor_id=2, actor_name="质检乙班")
    finally:
        ship_svc.clear_faults()

    # 升正整体回滚：影子仍是 shadow，发运栏仍是 shipped
    hold = query_one(
        world.db_path, "SELECT * FROM shadow_holds WHERE lot_id=?", (world.lot_id,)
    )
    assert hold["stage"] == "shadow"
    assert hold["confirmed_at"] is None
    assert hold["confirmed_by"] is None
    lot = world.lot_row()
    assert lot["ship_status"] == "shipped"
    assert lot["disposition"] == "shadow_hold"

    assert query_one(
        world.db_path,
        "SELECT COUNT(*) AS c FROM audit_chronicle WHERE lot_id=? AND event_code='mis_ship.hold_confirm'",
        (world.lot_id,),
    )["c"] == 0
    assert query_one(
        world.db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries WHERE lot_id=? AND entry_kind='hold_promotion'",
        (world.lot_id,),
    )["c"] == 0

    # 出窑合格页依旧显示「影子扣留中·待确认」，绝不假绿成已处理完
    page_row = _f10_row(world.client, world.token_op01)
    assert page_row["resolved"] is False
    assert "待确认" in page_row["disposition_label"]

    # 故障排除后经 HTTP 确认升正 -> 整车正式扣留
    r2 = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/hold-confirm",
        json={},
        headers=bearer(world.token_qc02),
    )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["ok"] is True
    assert body["hold"]["stage"] == "confirmed"

    lot_after = world.lot_row()
    assert lot_after["ship_status"] == "held"
    assert lot_after["disposition"] == "hold_confirmed"
    hold_after = query_one(
        world.db_path, "SELECT * FROM shadow_holds WHERE lot_id=?", (world.lot_id,)
    )
    assert hold_after["stage"] == "confirmed"
    assert int(hold_after["confirmed_by"]) == 2
    assert hold_after["confirmed_at"]

    page_done = _f10_row(world.client, world.token_op01)
    assert page_done["resolved"] is True
    assert page_done["status_label"] == "已正式扣留"
    assert "扣留" in page_done["disposition_label"]

    ev = [e for e in world.chronicle() if e["event_code"] == "mis_ship.hold_confirm"][0]
    assert ev["outcome"] == "committed"
    assert int(ev["qty_tubes"]) == WHOLE_QTY
    assert ev["before_status"] == "shipped"
    assert ev["after_status"] == "held"
    assert int(ev["actor_id"]) == 2

    stats = world.stats()
    assert stats["held_trucks"] == 1
    assert stats["shadow_pending_trucks"] == 0
    assert stats["in_transit_trucks"] == 0


# ---------------------------------------------------------------------------
# 3. 已正式扣留后再提交任何一路都必须 409；影子待确认时走退回也必须 409（择一）
# ---------------------------------------------------------------------------


def test_hold_terminal_blocks_other_routes(world) -> None:
    r = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "shadow_hold"},
        headers=bearer(world.token_op01),
    )
    assert r.status_code == 200
    r2 = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/hold-confirm",
        json={},
        headers=bearer(world.token_op01),
    )
    assert r2.status_code == 200

    for mode in ("return_truck", "shadow_hold"):
        rr = world.client.post(
            f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
            json={"mode": mode},
            headers=bearer(world.token_qc02),
        )
        assert rr.status_code == 409, (mode, rr.status_code, rr.text)

    # 重复确认同样冲突，且不产生第二条升正留痕
    rr = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/hold-confirm",
        json={},
        headers=bearer(world.token_qc02),
    )
    assert rr.status_code == 409
    assert query_one(
        world.db_path,
        "SELECT COUNT(*) AS c FROM audit_chronicle WHERE lot_id=? AND event_code='mis_ship.hold_confirm' AND outcome='committed'",
        (world.lot_id,),
    )["c"] == 1


def test_return_blocked_while_shadow_pending(world) -> None:
    r = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "shadow_hold"},
        headers=bearer(world.token_op01),
    )
    assert r.status_code == 200
    rr = world.client.post(
        f"/api/v1/shipping/lots/{world.lot_id}/wrong-ship",
        json={"mode": "return_truck"},
        headers=bearer(world.token_qc02),
    )
    assert rr.status_code == 409, rr.text
    # 没有任何退回分录，整车仍完整在影子匣
    assert query_one(
        world.db_path,
        "SELECT COUNT(*) AS c FROM disposition_entries WHERE lot_id=? AND entry_kind='tube_reversal'",
        (world.lot_id,),
    )["c"] == 0
    assert query_one(
        world.db_path, "SELECT qty_tubes FROM shadow_holds WHERE lot_id=?", (world.lot_id,)
    )["qty_tubes"] == WHOLE_QTY


# ---------------------------------------------------------------------------
# 4. 出窑合格页前端契约：页面必须提供两路处置与确认动作，且按 resolved 区分完成态
# ---------------------------------------------------------------------------


def test_shipping_page_contract_for_disposition(world) -> None:
    src = SHIPPING_JS.read_text(encoding="utf-8")
    # 调用新 API 客户端方法与两个后端动作
    assert "wrongShip" in src and "return_truck" in src
    assert "shadow_hold" in src and "confirmHold" in src
    # 必须渲染影子待确认 / 已处理完的区分（resolved 驱动徽章）
    assert "resolved" in src
    assert "影子扣留" in src and "待确认" in src
    # 编年留痕面板
    assert "audit" in src and "chronicle" in src

    api_src = (ROOT / "frontend" / "js" / "api.js").read_text(encoding="utf-8")
    assert "hold-confirm" in api_src
    assert "/audit/chronicle" in api_src


def test_dashboard_page_contract_shows_in_transit_trucks(world) -> None:
    src = DASHBOARD_JS.read_text(encoding="utf-8")
    assert "在途车数" in src
    assert "in_transit_trucks" in src
