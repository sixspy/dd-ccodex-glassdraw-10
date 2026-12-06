from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

from backend.audit import service as audit_svc
from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


# ---------------------------------------------------------------------------
# 切口 10「错发管须整车退回或影子扣留择一」——统一正确性口径
#
# 同一车 glassdraw-10（整车 N=40 支）在任一时刻只允许落在一条处置通道：
#   return_truck  甲写法：整车退回，冲销分录 + 发运栏 shipped->returned
#                         + 编年留痕收进同一事务，中途失败整体回滚（发运栏零改）。
#   shadow_hold   乙写法第一段：整车只进影子扣留匣（stage='shadow'），
#                         正式发运栏保持 shipped，页面显示「待确认」而非已处理完。
#   hold_confirmed 乙写法第二段：扣留确认后同一事务原子升正为 held。
# 两路命令靠 ship_lots.disposition 的条件 UPDATE（CAS）互斥，争用败路 409
# 并写 denied 编年留痕；任何数量都不得拆成两半各写一处。
# ---------------------------------------------------------------------------

STATUS_SHIPPED = "shipped"          # 已发出（错发时的正式发运栏）
STATUS_RETURNED = "returned"        # 已整车退回（终态）
STATUS_HELD = "held"                # 已正式扣留（终态）

DISP_RETURN = "return_truck"
DISP_SHADOW = "shadow_hold"
DISP_HELD = "hold_confirmed"

ENTRY_RETURN_BATCH = "return_batch"
ENTRY_TUBE_REVERSAL = "tube_reversal"
ENTRY_SHADOW_INTAKE = "shadow_intake"
ENTRY_HOLD_PROMOTION = "hold_promotion"

STATUS_LABELS: dict[str, str] = {
    "in_kiln": "在窑",
    "stamped": "已盖章",
    STATUS_SHIPPED: "已发出",
    STATUS_RETURNED: "已整车退回",
    STATUS_HELD: "已正式扣留",
    "shadow": "影子扣留中",  # 旧朴素写法可能留下的历史值
}

DISPOSITION_LABELS: dict[str | None, str] = {
    None: "未处置",
    DISP_RETURN: "整车退回已落账",
    DISP_SHADOW: "影子扣留中·待确认",
    DISP_HELD: "已升正扣留",
}


def enrich_lot(row: dict[str, Any]) -> dict[str, Any]:
    """给批次行补页面/看板直接使用的中文口径与完成标志。"""
    item = dict(row)
    ship_status = item.get("ship_status")
    disposition = item.get("disposition")
    item["status_label"] = STATUS_LABELS.get(ship_status, ship_status or "—")
    item["disposition_label"] = DISPOSITION_LABELS.get(
        disposition, str(disposition) if disposition else "未处置"
    )
    # 只有两条终态通道才算「处置完成」；影子待确认绝不能被页面当成已处理完
    item["resolved"] = disposition in (DISP_RETURN, DISP_HELD)
    return item


class DispositionFault(RuntimeError):
    """测试专用：模拟处置事务中途故障（注入点抛出）。"""


# 故障注入缝：point -> hook(ctx)，hook 抛异常即模拟该点失败。
# 生产路径不注册任何 hook；测试通过 install_fault/clear_faults 控制。
_FAULT_HOOKS: dict[str, Callable[[dict[str, Any]], None]] = {}


def install_fault(point: str, hook: Callable[[dict[str, Any]], None] | None) -> None:
    if hook is None:
        _FAULT_HOOKS.pop(point, None)
    else:
        _FAULT_HOOKS[point] = hook


def clear_faults() -> None:
    _FAULT_HOOKS.clear()


def _run_fault_point(point: str, ctx: dict[str, Any]) -> None:
    hook = _FAULT_HOOKS.get(point)
    if hook is not None:
        hook(ctx)


def list_lots(status: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        sql = """
        SELECT l.*, s.slot_code, r.run_code
        FROM ship_lots l
        LEFT JOIN kiln_slots s ON s.id = l.slot_id
        LEFT JOIN furnace_runs r ON r.id = l.run_id
        """
        if status:
            rows = fetch_all(conn, sql + " WHERE l.ship_status = ? ORDER BY l.id DESC", (status,))
        else:
            rows = fetch_all(conn, sql + " ORDER BY l.id DESC LIMIT 200")
        return [enrich_lot(r) for r in rows]
    finally:
        conn.close()


def list_slots() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(conn, "SELECT * FROM kiln_slots ORDER BY slot_code")
    finally:
        conn.close()


def occupy_slot(slot_id: int, delta: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        row = fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (slot_id,))
        if not row:
            return {"ok": False, "reason": "窑位不存在"}
        new_count = int(row["occupied_count"]) + delta
        if new_count < 0 or new_count > int(row["capacity_tubes"]):
            return {"ok": False, "reason": "占用超出容量"}
        conn.execute("UPDATE kiln_slots SET occupied_count = ? WHERE id = ?", (new_count, slot_id))
        conn.commit()
        return {"ok": True, "occupied_count": new_count}
    finally:
        conn.close()


def create_ship_lot(payload: dict[str, Any]) -> dict[str, Any]:
    conn = get_connection()
    try:
        code = payload.get("lot_code") or _next_lot_code(conn)
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                code,
                payload.get("run_id"),
                payload.get("slot_id"),
                int(payload["in_tube_count"]),
                payload.get("out_tube_count"),
                0,
                0,
                int(payload.get("trial_batch", 0)),
                payload.get("retail_tag", "hold"),
                "in_kiln",
                _utc_now(),
            ),
        )
        conn.commit()
        return {"ok": True, "lot": fetch_one(conn, "SELECT * FROM ship_lots WHERE lot_code = ?", (code,))}
    finally:
        conn.close()


def align_out_count(lot_id: int, out_count: int) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    ctx = {"count_mismatch": 1 if int(lot["in_tube_count"]) != out_count else 0}
    cuts = run_cut_checks("ship_lot", {**ctx, "wrong_ship_flag": lot.get("wrong_ship_flag", 0)})
    if any(c.get("block") for c in cuts if c.get("cut") == "入窑支数与出窑支数须同笔对齐"):
        return {"ok": False, "reason": "入窑支数与出窑支数须同笔对齐", "cuts": cuts}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET out_tube_count = ?, updated_at = ? WHERE id = ?",
            (out_count, _utc_now(), lot_id),
        )
        conn.commit()
        return {"ok": True, "lot": _get_lot(lot_id)}
    finally:
        conn.close()


def apply_pass_stamp(lot_id: int, stress_mpa: float, stamper_id: int) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    gauge_pending = fetch_one(
        get_connection(),
        "SELECT COUNT(*) AS c FROM wall_gauges WHERE sample_returned = 0",
    )
    ctx = {
        "sample_returned": 0 if gauge_pending and gauge_pending["c"] else 1,
        "stress_checked": lot.get("stress_checked", 0),
        "stamp_applied": lot.get("stamp_applied", 0),
    }
    cuts = run_cut_checks("ship_stamp", ctx)
    blocking = [c for c in cuts if c.get("block")]
    if blocking:
        return {"ok": False, "cuts": blocking}
    if not lot.get("stress_checked"):
        return {"ok": False, "reason": "出窑缺应力快测联检"}
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
            " VALUES (?,?,?,?,?)",
            (lot_id, stress_mpa, 0, _utc_now(), stamper_id),
        )
        conn.execute(
            "UPDATE ship_lots SET stamp_applied = 1, ship_status = 'stamped', updated_at = ? WHERE id = ?",
            (_utc_now(), lot_id),
        )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def record_stress_check(lot_id: int, stress_mpa: float) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    if not lot.get("stamp_applied") and stress_mpa > 0:
        cuts = run_cut_checks("ship_stamp", {"stamp_applied": 0})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "合格章未盖前应力栏禁预填"}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET stress_checked = 1, updated_at = ? WHERE id = ?",
            (_utc_now(), lot_id),
        )
        existing = fetch_one(conn, "SELECT id FROM stress_stamps WHERE lot_id = ?", (lot_id,))
        if existing:
            conn.execute(
                "UPDATE stress_stamps SET stress_mpa = ?, prefill_blocked = ? WHERE lot_id = ?",
                (stress_mpa, 0 if lot.get("stamp_applied") else 1, lot_id),
            )
        else:
            conn.execute(
                "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at)"
                " VALUES (?,?,?,?)",
                (lot_id, stress_mpa, 0 if lot.get("stamp_applied") else 1, _utc_now()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def _conflict(code: str, reason: str, lot: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": False, "code": code, "reason": reason, "lot": enrich_lot(lot) if lot else None}


def _record_race_denied(
    lot: dict[str, Any], mode: str, actor_id: int | None, actor_name: str | None, reason: str
) -> None:
    """争用败路留痕（独立短事务）；任何留痕失败都不应掩盖主冲突结论。"""
    try:
        audit_svc.record_denied(
            lot_id=int(lot["id"]),
            lot_code=lot.get("lot_code"),
            actor_id=actor_id,
            actor_name=actor_name,
            mode=mode,
            qty_tubes=int(lot.get("in_tube_count") or 0),
            before_status=lot.get("ship_status"),
            reason=reason,
        )
    except Exception:  # noqa: BLE001 - 审计留痕失败不改变互斥结论
        pass


def return_whole_truck(
    lot_id: int, actor_id: int | None = None, actor_name: str | None = None
) -> dict[str, Any]:
    """甲写法：整车退回。

    整车 N 支的状态翻转、1 条批次冲销 + N 条逐支冲销分录、窑位核对、
    编年留痕全部在**同一个数据库事务**内；故障/异常 -> rollback，
    正式发运栏零改、不留半笔冲销。
    """
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "code": "LOT_NOT_FOUND", "reason": "批次不存在"}
    if lot.get("disposition") == DISP_RETURN:
        return _conflict("ALREADY_DISPOSITIONED", "该车已整车退回并落账，不得重复退回", lot)
    if lot.get("disposition") == DISP_HELD:
        return _conflict("ALREADY_DISPOSITIONED", "该车已正式扣留，不能再走整车退回", lot)
    if lot.get("disposition") == DISP_SHADOW:
        return _conflict(
            "SHADOW_PENDING", "该车已进入影子扣留匣待确认，须先完成扣留确认（或撤销影子扣留）", lot
        )

    qty = int(lot["in_tube_count"])
    now = _utc_now()
    conn = get_connection()
    try:
        # 1) CAS 抢占：只有 disposition IS NULL 的车能被退回路认领，同时翻转发运栏
        cur = conn.execute(
            "UPDATE ship_lots SET disposition = ?, ship_status = ?, updated_at = ? "
            "WHERE id = ? AND disposition IS NULL",
            (DISP_RETURN, STATUS_RETURNED, now, lot_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            _record_race_denied(
                lot, DISP_RETURN, actor_id, actor_name, "退回提交时该车已被另一路处置认领"
            )
            return _conflict(
                "ALREADY_DISPOSITIONED", "该车已由退回/扣留另一路抢先处置，退回请求被拒", lot
            )

        # 2) 整车冲销分录：一条整车批次 + qty 条逐支冲销（半车不能冒充整车）
        conn.execute(
            "INSERT INTO disposition_entries "
            "(entry_no, lot_id, entry_kind, qty_tubes, direction, actor_id, detail_json, created_at) "
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                f"{lot['lot_code']}-RET-BATCH",
                lot_id,
                ENTRY_RETURN_BATCH,
                qty,
                "reversal",
                actor_id,
                json.dumps({"whole_truck": True, "tube_lines": qty}, ensure_ascii=False),
                now,
            ),
        )
        for i in range(1, qty + 1):
            conn.execute(
                "INSERT INTO disposition_entries "
                "(entry_no, lot_id, entry_kind, qty_tubes, direction, actor_id, detail_json, created_at) "
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    f"{lot['lot_code']}-RET-{i:03d}",
                    lot_id,
                    ENTRY_TUBE_REVERSAL,
                    1,
                    "reversal",
                    actor_id,
                    json.dumps({"tube_index": i, "whole_qty": qty}, ensure_ascii=False),
                    now,
                ),
            )
            _run_fault_point(
                "return_reversal_line",
                {"lot_id": lot_id, "inserted_lines": i, "total_lines": qty},
            )

        # 3) 窑位占位核对：本车管子对应的窑位在同事务内读核（数量口径随整车一致）
        slot_info: dict[str, Any] | None = None
        if lot.get("slot_id"):
            slot = fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (lot["slot_id"],))
            if slot:
                slot_info = {
                    "slot_id": slot["id"],
                    "slot_code": slot["slot_code"],
                    "occupied_count": int(slot["occupied_count"]),
                    "capacity_tubes": int(slot["capacity_tubes"]),
                }

        # 4) 编年审计留痕（同事务提交）
        audit_svc.append_event(
            conn,
            event_code=audit_svc.EVENT_RETURN,
            outcome="committed",
            terminal=1,
            lot_id=lot_id,
            lot_code=lot.get("lot_code"),
            actor_id=actor_id,
            actor_name=actor_name,
            mode=DISP_RETURN,
            qty_tubes=qty,
            before_status=lot.get("ship_status"),
            after_status=STATUS_RETURNED,
            detail={"tube_reversal_lines": qty, "slot": slot_info or {}},
            created_at=now,
        )
        _run_fault_point("return_before_commit", {"lot_id": lot_id, "qty": qty})

        conn.commit()
        return {
            "ok": True,
            "mode": DISP_RETURN,
            "qty_tubes": qty,
            "reversal": {"batch_entries": 1, "tube_lines": qty},
            "slot": slot_info,
            "lot": enrich_lot(_get_lot(lot_id) or {}),
        }
    except DispositionFault:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def open_shadow_hold(
    lot_id: int,
    actor_id: int | None = None,
    actor_name: str | None = None,
    reason: str = "错发管影子扣留",
) -> dict[str, Any]:
    """乙写法第一段：错发管只进影子扣留匣。

    只插入 ``shadow_holds(stage='shadow')`` 与整车影子入库分录 + 非终态审计；
    正式发运栏 ``ship_status`` 保持 ``shipped`` 零改。待 ``confirm_shadow_hold``
    确认后才原子升正为扣留态。CAS 保证与退回路争用时只有一路认领成功。
    """
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "code": "LOT_NOT_FOUND", "reason": "批次不存在"}
    if lot.get("disposition") == DISP_RETURN:
        return _conflict("ALREADY_DISPOSITIONED", "该车已整车退回，不能再进影子扣留", lot)
    if lot.get("disposition") == DISP_HELD:
        return _conflict("ALREADY_DISPOSITIONED", "该车已正式扣留", lot)
    if lot.get("disposition") == DISP_SHADOW:
        existing = _get_open_shadow_hold(lot_id)
        return {
            "ok": True,
            "mode": DISP_SHADOW,
            "already_open": True,
            "hold": {"id": existing["id"] if existing else None, "stage": "shadow",
                     "qty_tubes": int(existing["qty_tubes"]) if existing else int(lot["in_tube_count"])},
            "next_action": "confirm_hold",
            "lot": enrich_lot(lot),
        }

    qty = int(lot["in_tube_count"])
    now = _utc_now()
    conn = get_connection()
    try:
        cur = conn.execute(
            "UPDATE ship_lots SET disposition = ?, updated_at = ? "
            "WHERE id = ? AND disposition IS NULL",
            (DISP_SHADOW, now, lot_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            _record_race_denied(
                lot, DISP_SHADOW, actor_id, actor_name, "影子扣留提交时该车已被另一路处置认领"
            )
            return _conflict(
                "ALREADY_DISPOSITIONED", "该车已由退回/扣留另一路抢先处置，影子扣留请求被拒", lot
            )

        hold_cur = conn.execute(
            "INSERT INTO shadow_holds (lot_id, hold_reason, qty_tubes, active, stage, created_at) "
            " VALUES (?,?,?,1,'shadow',?)",
            (lot_id, reason, qty, now),
        )
        hold_id = int(hold_cur.lastrowid)
        conn.execute(
            "INSERT INTO disposition_entries "
            "(entry_no, lot_id, entry_kind, qty_tubes, direction, actor_id, detail_json, created_at) "
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                f"{lot['lot_code']}-SHADOW-{hold_id:04d}",
                lot_id,
                ENTRY_SHADOW_INTAKE,
                qty,
                "intake",
                actor_id,
                json.dumps({"hold_id": hold_id, "stage": "shadow"}, ensure_ascii=False),
                now,
            ),
        )
        audit_svc.append_event(
            conn,
            event_code=audit_svc.EVENT_SHADOW_INTAKE,
            outcome="committed",
            terminal=0,
            lot_id=lot_id,
            lot_code=lot.get("lot_code"),
            actor_id=actor_id,
            actor_name=actor_name,
            mode=DISP_SHADOW,
            qty_tubes=qty,
            before_status=lot.get("ship_status"),
            after_status=lot.get("ship_status"),  # 发运栏零改
            detail={"hold_id": hold_id, "stage": "shadow", "next_action": "confirm_hold"},
            created_at=now,
        )
        _run_fault_point("shadow_intake", {"lot_id": lot_id, "hold_id": hold_id})

        conn.commit()
        hold = fetch_one(conn, "SELECT * FROM shadow_holds WHERE id = ?", (hold_id,))
        return {
            "ok": True,
            "mode": DISP_SHADOW,
            "qty_tubes": qty,
            "hold": hold,
            "next_action": "confirm_hold",
            "lot": enrich_lot(_get_lot(lot_id) or {}),
        }
    except DispositionFault:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def confirm_shadow_hold(
    lot_id: int, actor_id: int | None = None, actor_name: str | None = None
) -> dict[str, Any]:
    """乙写法第二段：扣留确认后原子升正为正式扣留态。

    影子记录 stage shadow->confirmed、发运栏 shipped->held、升正分录、
    终态审计在同一事务；注入故障则整体回滚，页面仍停在「影子扣留中·待确认」。
    """
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "code": "LOT_NOT_FOUND", "reason": "批次不存在"}
    if lot.get("disposition") == DISP_HELD:
        return _conflict("ALREADY_DISPOSITIONED", "该车已升正为正式扣留，无需重复确认", lot)
    if lot.get("disposition") == DISP_RETURN:
        return _conflict("ALREADY_DISPOSITIONED", "该车已整车退回，不存在待确认影子扣留", lot)
    if lot.get("disposition") != DISP_SHADOW:
        return {"ok": False, "code": "NO_SHADOW_HOLD", "reason": "该车尚未进入影子扣留匣，无待确认扣留"}

    qty = int(lot["in_tube_count"])
    now = _utc_now()
    conn = get_connection()
    try:
        hold_cur = conn.execute(
            "UPDATE shadow_holds SET stage = 'confirmed', active = 1, "
            "confirmed_by = ?, confirmed_at = ? "
            "WHERE lot_id = ? AND stage = 'shadow' AND active = 1",
            (actor_id, now, lot_id),
        )
        if hold_cur.rowcount != 1:
            conn.rollback()
            return _conflict("SHADOW_NOT_FOUND", "未找到可确认的影子扣留记录", lot)

        lot_cur = conn.execute(
            "UPDATE ship_lots SET disposition = ?, ship_status = ?, updated_at = ? "
            "WHERE id = ? AND disposition = ?",
            (DISP_HELD, STATUS_HELD, now, lot_id, DISP_SHADOW),
        )
        if lot_cur.rowcount != 1:
            conn.rollback()
            return _conflict("ALREADY_DISPOSITIONED", "批次状态已变化，升正中止", lot)

        conn.execute(
            "INSERT INTO disposition_entries "
            "(entry_no, lot_id, entry_kind, qty_tubes, direction, actor_id, detail_json, created_at) "
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                f"{lot['lot_code']}-HOLD-PROMOTE",
                lot_id,
                ENTRY_HOLD_PROMOTION,
                qty,
                "promote",
                actor_id,
                json.dumps({"from_stage": "shadow", "to_stage": "confirmed"}, ensure_ascii=False),
                now,
            ),
        )
        # 故障注入点：状态更新与分录之后、审计/提交之前失败 -> 全部回滚
        _run_fault_point(
            "hold_promote_after_lot_update", {"lot_id": lot_id, "qty": qty}
        )

        audit_svc.append_event(
            conn,
            event_code=audit_svc.EVENT_HOLD_CONFIRM,
            outcome="committed",
            terminal=1,
            lot_id=lot_id,
            lot_code=lot.get("lot_code"),
            actor_id=actor_id,
            actor_name=actor_name,
            mode=DISP_HELD,
            qty_tubes=qty,
            before_status=STATUS_SHIPPED,
            after_status=STATUS_HELD,
            detail={"promotion": "shadow -> confirmed"},
            created_at=now,
        )
        conn.commit()

        hold = fetch_one(conn, "SELECT * FROM shadow_holds WHERE lot_id = ? ORDER BY id DESC LIMIT 1", (lot_id,))
        return {
            "ok": True,
            "mode": DISP_HELD,
            "qty_tubes": qty,
            "hold": hold,
            "lot": enrich_lot(_get_lot(lot_id) or {}),
        }
    except DispositionFault:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def wrong_ship_disposition(
    lot_id: int,
    mode: str,
    actor_id: int | None = None,
    actor_name: str | None = None,
) -> dict[str, Any]:
    """旧入口兼容分发：mode 仅接受 return_truck / shadow_hold（择一）。"""
    if mode == DISP_RETURN:
        return return_whole_truck(lot_id, actor_id, actor_name)
    if mode == DISP_SHADOW:
        return open_shadow_hold(lot_id, actor_id, actor_name)
    return {"ok": False, "code": "BAD_MODE", "reason": "须整车退回或影子扣留择一"}


def set_retail_tag(lot_id: int, tag: str) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    trial = int(lot.get("trial_batch", 0))
    if trial and tag == "retail":
        cuts = run_cut_checks("ship_lot", {"trial_retail_mismatch": 1})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "试拉批次被库页标成量产可售"}
    conn = get_connection()
    try:
        conn.execute("UPDATE ship_lots SET retail_tag = ?, updated_at = ? WHERE id = ?", (tag, _utc_now(), lot_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def shipping_dashboard() -> dict[str, Any]:
    conn = get_connection()
    try:
        stamped = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE stamp_applied = 1")
        in_kiln = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'in_kiln'")
        in_transit = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'shipped'")
        returned = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'returned'")
        held = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'held'")
        shadow_pending = fetch_one(
            conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE disposition = 'shadow_hold'"
        )
        wrong_open = fetch_one(
            conn,
            "SELECT COUNT(*) AS c FROM ship_lots WHERE wrong_ship_flag = 1 AND disposition IS NULL",
        )
        slots = fetch_all(conn, "SELECT slot_code, occupied_count, capacity_tubes FROM kiln_slots")
        return {
            "stamped_lots": stamped["c"] if stamped else 0,
            "in_kiln_lots": in_kiln["c"] if in_kiln else 0,
            # 总览看板「在途车数」：已发出但尚未整车退回/正式扣留的车
            "in_transit_trucks": in_transit["c"] if in_transit else 0,
            "returned_trucks": returned["c"] if returned else 0,
            "held_trucks": held["c"] if held else 0,
            "shadow_pending_trucks": shadow_pending["c"] if shadow_pending else 0,
            "wrong_ship_open": wrong_open["c"] if wrong_open else 0,
            "slots": slots,
        }
    finally:
        conn.close()


def _get_lot(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
    finally:
        conn.close()


def _get_open_shadow_hold(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return fetch_one(
            conn,
            "SELECT * FROM shadow_holds WHERE lot_id = ? AND stage = 'shadow' "
            "ORDER BY id DESC LIMIT 1",
            (lot_id,),
        )
    finally:
        conn.close()


def _next_lot_code(conn) -> str:
    cur = conn.execute("SELECT COUNT(*) AS c FROM ship_lots")
    n = int(cur.fetchone()["c"]) + 1
    return f"LOT-{datetime.now().strftime('%Y%m%d')}-{n:04d}"