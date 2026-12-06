(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  const EVENT_LABELS = {
    "mis_ship.return": "整车退回落账",
    "mis_ship.shadow_intake": "影子扣留入库",
    "mis_ship.hold_confirm": "扣留确认升正",
    "mis_ship.disposition_denied": "争用提交被拒",
  };

  function badge(text, kind) {
    return h("span", { class: "badge " + (kind || "") }, text || "—");
  }

  function shipStatusKind(l) {
    if (l.ship_status === "returned" || l.ship_status === "held" || l.ship_status === "stamped") {
      return "ok";
    }
    if (l.ship_status === "shipped") return "warn";
    return "";
  }

  function dispositionKind(l) {
    if (l.resolved) return "ok";
    if (l.disposition === "shadow_hold") return "warn";
    if (l.wrong_ship_flag) return "err";
    return "";
  }

  function fmtTime(s) {
    return s ? String(s).replace("T", " ").replace("Z", "") : "—";
  }

  const ShippingView = defineComponent({
    name: "ShippingView",
    setup() {
      const lots = ref([]);
      const chronicle = ref([]);
      const stress = ref(70);
      const outCount = ref(48);
      const selectedId = ref(1);
      const err = ref("");
      const ok = ref("");
      const busy = ref(false);

      async function load() {
        const res = await GlassApi.shipping.lots();
        lots.value = res.items || [];
        const f10 = lots.value.find(function (l) { return l.lot_code === "glassdraw-10"; });
        if (f10) {
          selectedId.value = f10.id;
          outCount.value = f10.in_tube_count || 40;
        } else if (lots.value.length) {
          selectedId.value = lots.value[0].id;
        }
        try {
          const auditRes = await GlassApi.audit.chronicle("glassdraw-10");
          chronicle.value = auditRes.items || [];
        } catch (_e) {
          chronicle.value = [];
        }
      }

      async function doStress() {
        err.value = "";
        try {
          await GlassApi.shipping.stress(selectedId.value, stress.value);
          ok.value = "应力快测已登记";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function doStamp() {
        err.value = "";
        try {
          await GlassApi.shipping.stamp(selectedId.value, stress.value);
          ok.value = "出窑合格章已盖";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function alignOut() {
        err.value = "";
        try {
          await GlassApi.shipping.outCount(selectedId.value, outCount.value);
          ok.value = "出窑支数已对齐";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function dispose(lot, mode) {
        err.value = "";
        ok.value = "";
        const tip =
          mode === "return_truck"
            ? "确认对 " + lot.lot_code + " 整车 " + lot.in_tube_count +
              " 支错发管执行【整车退回】？\n冲销分录与正式发运栏将在同一事务落账，中途失败整体回滚。"
            : "确认将 " + lot.lot_code + " 整车 " + lot.in_tube_count +
              " 支错发管送入【影子扣留匣】？\n此时正式发运栏仍为「已发出」，需再做扣留确认才升正为正式扣留。";
        if (!window.confirm(tip)) return;
        busy.value = true;
        try {
          const res = await GlassApi.shipping.wrongShip(lot.id, mode);
          ok.value =
            mode === "return_truck"
              ? "整车 " + res.qty_tubes + " 支退回落账完成：冲销 " +
                (res.reversal ? res.reversal.tube_lines : lot.in_tube_count) + " 笔逐支分录已同事务提交"
              : "整车 " + (res.hold ? res.hold.qty_tubes : lot.in_tube_count) +
                " 支已进入影子扣留匣（待确认升正）";
          await load();
        } catch (e) {
          err.value = e.message;
        } finally {
          busy.value = false;
        }
      }

      async function confirmHold(lot) {
        err.value = "";
        ok.value = "";
        if (!window.confirm(
          "确认将 " + lot.lot_code + " 影子扣留的整车 " + lot.in_tube_count +
          " 支【原子升正为正式扣留态】？\n影子记录、发运栏与编年留痕将在同一事务提交。"
        )) return;
        busy.value = true;
        try {
          const res = await GlassApi.shipping.confirmHold(lot.id);
          ok.value = "扣留确认完成：" + res.qty_tubes + " 支已原子升正为正式扣留";
          await load();
        } catch (e) {
          err.value = e.message;
        } finally {
          busy.value = false;
        }
      }

      onMounted(load);

      function actionButtons(l) {
        if (!l.wrong_ship_flag) return h("span", { style: "opacity:.55" }, "—");
        if (l.resolved) return badge(l.disposition_label, "ok");
        const btns = [];
        if (l.disposition === "shadow_hold") {
          btns.push(
            h("button", {
              class: "secondary",
              disabled: busy.value,
              onClick: function () { confirmHold(l); },
            }, "确认升正扣留")
          );
          return h("div", { class: "toolbar", style: "margin:0" }, btns);
        }
        btns.push(
          h("button", {
            disabled: busy.value,
            onClick: function () { dispose(l, "return_truck"); },
          }, "整车退回"),
          h("button", {
            class: "secondary",
            disabled: busy.value,
            onClick: function () { dispose(l, "shadow_hold"); },
          }, "影子扣留")
        );
        return h("div", { class: "toolbar", style: "margin:0" }, btns);
      }

      return function render() {
        const f10 = lots.value.find(function (l) { return l.lot_code === "glassdraw-10"; });
        const canReturn = !!f10 && !f10.resolved && f10.disposition !== "shadow_hold" && !busy.value;
        const canShadow = !!f10 && !f10.resolved && f10.disposition !== "shadow_hold" && !busy.value;
        const canConfirm = !!f10 && f10.disposition === "shadow_hold" && !busy.value;

        return h("div", {}, [
          h("h2", { class: "page-title" }, "出窑合格"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          ok.value ? h("div", { class: "alert ok" }, ok.value) : null,

          h("div", { class: "card" }, [
            h("h3", {}, "合格章与应力联检"),
            h("label", {}, "批次 ID"),
            h("input", {
              type: "number",
              value: selectedId.value,
              onInput: function (e) {
                selectedId.value = Number(e.target.value);
              },
            }),
            h("label", {}, "应力 MPa"),
            h("input", {
              type: "number",
              value: stress.value,
              onInput: function (e) {
                stress.value = Number(e.target.value);
              },
            }),
            h("label", {}, "出窑支数"),
            h("input", {
              type: "number",
              value: outCount.value,
              onInput: function (e) {
                outCount.value = Number(e.target.value);
              },
            }),
            h("div", { class: "toolbar" }, [
              h("button", { class: "secondary", onClick: doStress }, "登记应力"),
              h("button", { onClick: alignOut }, "对齐支数"),
              h("button", { onClick: doStamp }, "盖合格章"),
            ]),
          ]),

          h("div", { class: "card" }, [
            h("h3", {}, "错发处置 · 整车退回或影子扣留择一（glassdraw-10）"),
            f10
              ? h("div", { style: "line-height:1.9" }, [
                  h("div", {}, [
                    "编号：", h("strong", {}, f10.lot_code),
                    "　整车：", h("strong", {}, String(f10.in_tube_count) + " 支"),
                    "　占窑位：", h("strong", {}, f10.slot_code || "—"),
                  ]),
                  h("div", {}, [
                    "发运栏：", badge(f10.status_label, shipStatusKind(f10)),
                    "　处置口径：", badge(f10.disposition_label, dispositionKind(f10)),
                  ]),
                  h("p", { style: "color:#5a8fb0;font-size:0.86rem;margin:0.5rem 0" },
                    "口径：整车 40 支只能择一落账。甲路「整车退回」把冲销分录与发运栏翻转收进同一事务，中途失败发运栏零改、不留半笔冲销；" +
                    "乙路「影子扣留」整车先进影子匣（发运栏仍为已发出、页面仅显示待确认），扣留确认后才原子升正为正式扣留。" +
                    "两路并发由批次处置状态 CAS 互斥，败路 409 并留审计痕，绝不拆成两半各写一处。"),
                  h("div", { class: "toolbar" }, [
                    h("button", {
                      disabled: !canReturn,
                      onClick: function () { dispose(f10, "return_truck"); },
                    }, "甲 · 整车退回（同事务冲销）"),
                    h("button", {
                      class: "secondary",
                      disabled: !canShadow,
                      onClick: function () { dispose(f10, "shadow_hold"); },
                    }, "乙 · 送入影子扣留匣"),
                    canConfirm
                      ? h("button", {
                          onClick: function () { confirmHold(f10); },
                        }, "乙 · 确认升正为正式扣留")
                      : null,
                  ]),
                  f10.disposition === "shadow_hold"
                    ? h("div", { class: "alert warn", style: "margin-top:0.5rem" },
                        "影子扣留中：该车尚未正式处置完，出窑合格页不得记为已处理；请执行「确认升正」。")
                    : null,
                ])
              : h("p", {}, "未找到 glassdraw-10 错发夹具"),
          ]),

          h("div", { class: "card" }, [
            h(
              "table",
              { class: "data" },
              h("thead", {}, [
                h("tr", {}, [
                  h("th", {}, "批次"),
                  h("th", {}, "入窑"),
                  h("th", {}, "出窑"),
                  h("th", {}, "应力"),
                  h("th", {}, "合格章"),
                  h("th", {}, "发运栏"),
                  h("th", {}, "处置口径"),
                  h("th", {}, "错发处置操作"),
                ]),
              ]),
              h(
                "tbody",
                {},
                lots.value.map(function (l) {
                  return h("tr", { key: l.id }, [
                    h("td", {}, l.lot_code),
                    h("td", {}, l.in_tube_count),
                    h("td", {}, l.out_tube_count != null ? l.out_tube_count : "—"),
                    h("td", {}, l.stress_checked ? "已检" : "未检"),
                    h("td", {}, l.stamp_applied ? "已盖" : "未盖"),
                    h("td", {}, badge(l.status_label || l.ship_status, shipStatusKind(l))),
                    h("td", {}, badge(l.disposition_label || "未处置", dispositionKind(l))),
                    h("td", {}, actionButtons(l)),
                  ]);
                })
              )
            ),
          ]),

          h("div", { class: "card" }, [
            h("h3", {}, "编年处置留痕（glassdraw-10）"),
            chronicle.value.length === 0
              ? h("p", { style: "opacity:.6" }, "尚无处置留痕——错发的一车仍停在门口，账上未退回也未扣留。")
              : h(
                  "table",
                  { class: "data" },
                  h("thead", {}, [
                    h("tr", {}, [
                      h("th", {}, "序号"),
                      h("th", {}, "时间(UTC)"),
                      h("th", {}, "事件"),
                      h("th", {}, "处置人"),
                      h("th", {}, "通道"),
                      h("th", {}, "支数"),
                      h("th", {}, "状态变迁"),
                      h("th", {}, "结果"),
                    ]),
                  ]),
                  h(
                    "tbody",
                    {},
                    chronicle.value.map(function (e) {
                      const done = e.outcome === "committed" && Number(e.terminal) === 1;
                      const denied = e.outcome === "denied";
                      return h("tr", { key: e.id }, [
                        h("td", {}, String(e.seq)),
                        h("td", {}, fmtTime(e.created_at)),
                        h("td", {}, EVENT_LABELS[e.event_code] || e.event_code),
                        h("td", {}, e.actor_name || (e.actor_id ? "#" + e.actor_id : "—")),
                        h("td", {}, e.mode || "—"),
                        h("td", {}, String(e.qty_tubes || 0)),
                        h("td", {}, (e.before_status || "—") + " → " + (e.after_status || "—")),
                        h("td", {}, badge(
                          denied ? "争用被拒" : (Number(e.terminal) === 1 ? "已落账" : "非终态/在途"),
                          denied ? "err" : (done ? "ok" : "warn")
                        )),
                      ]);
                    })
                  )
                ),
          ]),
        ]);
      };
    },
  });

  global.GlassShippingView = ShippingView;
})(window);
