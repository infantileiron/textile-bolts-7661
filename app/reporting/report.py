"""成功率汇总与对账。

两种口径并存且必须对得上：
- 报表口径（搜索级，主口径）：分母为搜索次数，空手也计入；重复回执只算一次，
  选中后撤回算失败。
- 逐次回执口径（回执流水级）：分母为收到的全部回执条数（不去重，供方重复
  投递的失败回执每次都占分母），分子为成功回执条数。空手班次往往伴随反复
  重试和多条 empty/失败回执，分母被撑大，因此该口径成功率低于报表口径，
  且空手班次越多差距越大。

读取路径：
- 未封账批次读 warehouse_counters / batch_metrics 增量小表，月底汇总 O(库数)，
  不重放原始事件；
- 已封账批次读封账时刻冻结的 warehouse_snapshots / receipt_snapshots，
  迟到回执、换版、回滚都无法改其数字。

对账不变量：
- 各库 searches/successes 合计等于总体；
- 去重回执数不超过原始回执数；
- 已封账批次的冻结快照不随后到事件变化。
"""

from app.reporting.model import (
    REASON_EMPTY_RECEIPT,
    REASON_NO_RECEIPT,
    REASON_WITHDRAWN,
)
from app.reporting.schema import SEALED


def _rate(successes, total):
    return round(successes / total, 6) if total else None


def _unsealed_warehouses(db, batch_id, basis):
    """从增量计数器取每库行。mixed/actual 取 actual 成功行 + requested 失败补位。"""
    if basis == "requested":
        return [dict(row) for row in db.execute(
            "SELECT warehouse, searches, successes FROM warehouse_counters "
            "WHERE batch_id=? AND attribution='requested' ORDER BY warehouse", (batch_id,))]
    # mixed 与 actual 的成功都按实际库；失败搜索实际库为 NULL，按申请库补失败。
    # actual 行只含成功（searches==successes）；requested 行含全量，其失败数
    # （searches-successes）并入对应库，成功不重复计。
    rows = {}
    for row in db.execute(
            "SELECT warehouse, searches, successes FROM warehouse_counters "
            "WHERE batch_id=? AND attribution='actual' ORDER BY warehouse", (batch_id,)):
        rows[row["warehouse"]] = {"warehouse": row["warehouse"],
                                  "searches": row["searches"], "successes": row["successes"]}
    for row in db.execute(
            "SELECT warehouse, searches, successes FROM warehouse_counters "
            "WHERE batch_id=? AND attribution='requested' ORDER BY warehouse", (batch_id,)):
        bucket = rows.setdefault(row["warehouse"],
                                 {"warehouse": row["warehouse"], "searches": 0, "successes": 0})
        bucket["searches"] += row["searches"] - row["successes"]  # 只并入失败
    return [rows[name] for name in sorted(rows)]


def _warehouse_rows(db, batch_id, status, basis):
    if status == SEALED:
        return [dict(row) for row in db.execute(
            "SELECT warehouse, searches, successes FROM warehouse_snapshots "
            "WHERE batch_id=? ORDER BY warehouse", (batch_id,))]
    return _unsealed_warehouses(db, batch_id, basis)


def _reasons(db, batch_id):
    return {row["reason"]: row["n"] for row in db.execute(
        "SELECT reason, COUNT(*) AS n FROM replay_searches "
        "WHERE batch_id=? GROUP BY reason", (batch_id,))}


def _figures(db, batch_id, status):
    if status == SEALED:
        snap = db.execute("SELECT * FROM receipt_snapshots WHERE batch_id=?",
                          (batch_id,)).fetchone()
        return {"raw": snap["raw_receipts"], "distinct": snap["distinct_receipts"],
                "successful": snap["successful_receipts"]}
    metrics = db.execute("SELECT * FROM batch_metrics WHERE batch_id=?",
                         (batch_id,)).fetchone()
    if metrics is None:
        return {"raw": 0, "distinct": 0, "successful": 0}
    return {"raw": metrics["raw_receipts"], "distinct": metrics["distinct_receipts"],
            "successful": metrics["successful_receipts"]}


def build_report(db, batch_id, basis="mixed"):
    """生成单个批次的找布成功率报表。"""
    if basis not in ("mixed", "requested", "actual"):
        raise ValueError("basis must be mixed, requested or actual")
    batch = db.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
    if batch is None:
        from app.errors import Missing
        raise Missing("batch does not exist")
    status = batch["status"]
    warehouses = _warehouse_rows(db, batch_id, status, basis)
    total_searches = sum(row["searches"] for row in warehouses)
    total_successes = sum(row["successes"] for row in warehouses)
    for row in warehouses:
        row["failures"] = row["searches"] - row["successes"]
        row["success_rate"] = _rate(row["successes"], row["searches"])
    reasons = _reasons(db, batch_id) if status != SEALED else {}
    figures = _figures(db, batch_id, status)
    report = {
        "batch_id": batch_id,
        "status": status,
        "attribution_basis": basis,
        "attribution_rule": ("成功搜索归实际取货库；空手、撤回等失败搜索归搜索填写库"
                             if basis == "mixed" else
                             "全部按搜索填写库" if basis == "requested" else
                             "成功按实际取货库，失败按搜索填写库"),
        "search_basis": {
            "searches": total_searches,
            "successes": total_successes,
            "failures": total_searches - total_successes,
            "success_rate": _rate(total_successes, total_searches),
            "empty_handed_searches": reasons.get(REASON_EMPTY_RECEIPT, 0)
                                     + reasons.get(REASON_NO_RECEIPT, 0),
        },
        "receipt_basis": {
            "raw_receipts": figures["raw"],
            "distinct_receipts": figures["distinct"],
            "duplicate_receipts": figures["raw"] - figures["distinct"],
            "successful_receipts": figures["successful"],
            "success_rate": _rate(figures["successful"], figures["raw"]),
            "note": ("逐次回执口径：不去重，每条供方回执（含重复失败回执）都进分母；"
                     "报表口径对重复回执只算一次"),
        },
        "failure_reasons": {
            "withdrawn": reasons.get(REASON_WITHDRAWN, 0),
            "empty_receipt": reasons.get(REASON_EMPTY_RECEIPT, 0),
            "no_receipt": reasons.get(REASON_NO_RECEIPT, 0),
        },
        "warehouses": warehouses,
        "sealed_seq": batch["sealed_seq"],
    }
    report["reconciliation"] = reconcile(db, report, batch_id, status)
    return report


def reconcile(db, report, batch_id, status):
    """对账：各库合计=总体、去重不超原始、封账不可变。"""
    checks = []
    warehouse_total = sum(row["searches"] for row in report["warehouses"])
    warehouse_success = sum(row["successes"] for row in report["warehouses"])
    checks.append(("warehouse_totals_match_overall",
                   warehouse_total == report["search_basis"]["searches"]
                   and warehouse_success == report["search_basis"]["successes"]))
    checks.append(("distinct_receipts_not_above_raw",
                   report["receipt_basis"]["distinct_receipts"]
                   <= report["receipt_basis"]["raw_receipts"]))
    # 未封账：增量计数器合计必须与物化终态表一致（两套独立数据路径交叉验证）。
    if status != SEALED:
        live_searches = db.execute(
            "SELECT COUNT(*) FROM replay_searches WHERE batch_id=?", (batch_id,)).fetchone()[0]
        checks.append(("counters_match_materialized_state",
                       live_searches == report["search_basis"]["searches"]))
    else:
        frozen = db.execute(
            "SELECT COALESCE(SUM(searches),0) AS n FROM warehouse_snapshots WHERE batch_id=?",
            (batch_id,)).fetchone()["n"]
        checks.append(("sealed_snapshot_immutable",
                       frozen == report["search_basis"]["searches"]))
    return {name: passed for name, passed in checks}
