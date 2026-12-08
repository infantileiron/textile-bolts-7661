"""事件回放引擎。

设计要点：
- 原始事件只追加，换版/回滚在 retractions 登记并把 raw_events.tombstone 置位；
  任意时刻重放结果确定、幂等。
- 入库即落类型化列，回放全部走真实列上的索引聚合：
  * 去重依赖 replay_receipts 主键 + INSERT OR IGNORE（最早一条胜出）；
  * 终态用纯列 CASE/GROUP BY 计算，不用窗口函数、不解析 JSON。
- 入库走增量物化，只重算本块触及的搜索；月底全量重放为两次集合式语句。
- 已封账批次的冻结快照不会被任何迟到写入或回滚改写。
- 终态语义与 app.reporting.model.classify/attribute 一致，由同一套测试交叉覆盖。
"""

import json

from app.errors import BusinessError, Conflict, Missing
from app.reporting.model import normalize_receipt, normalize_search
from app.reporting.schema import RECEIPT_EVENT, SEALED, SEARCH_EVENT, UNSEALED

# 去重回执：按 seq 顺序插入，主键冲突（同 search+receipt）时保留最早一条。
# 全量重放用 INNER JOIN 有效搜索，天然剔除搜索已被墓碑剔除的孤儿回执；
# 增量路径下推 touched 过滤，只处理本块触及的搜索。
_DISTINCT_INSERT = """
INSERT OR IGNORE INTO replay_receipts(batch_id,search_id,receipt_id,event,warehouse)
SELECT r.batch_id, r.search_id, r.receipt_id, r.event, r.warehouse
FROM raw_events r
JOIN (
    SELECT DISTINCT search_id FROM raw_events
    WHERE kind='search' AND tombstone=0 AND batch_id=?{valid_filter}
) valid ON valid.search_id = r.search_id
WHERE r.kind='receipt' AND r.tombstone=0 AND r.batch_id=?{receipt_filter}
ORDER BY r.seq
"""

# staging 表的过滤片段（带批次隔离）；拼在 search_id 条件之后。
_TOUCHED_VALID = " AND search_id IN (SELECT search_id FROM staging_touched WHERE batch_id=?)"
_TOUCHED_RECEIPT = " AND r.search_id IN (SELECT search_id FROM staging_touched WHERE batch_id=?)"
_TOUCHED_STATE = " AND s.search_id IN (SELECT search_id FROM staging_touched WHERE batch_id=?)"

# 搜索终态：withdrawn 优先（选中后撤回即失败），found/selected 算成功，
# 仅 empty 或无回执算失败；失败搜索 actual 置 NULL，混合口径因此回退到申请库。
_STATE_INSERT = """
INSERT INTO replay_searches(batch_id,search_id,requested_warehouse,
                            actual_warehouse,outcome,reason)
SELECT batch_id, search_id, requested_warehouse,
       CASE WHEN outcome='success' THEN actual_warehouse ELSE NULL END,
       outcome, reason
FROM (
    SELECT s.batch_id, s.search_id, s.warehouse AS requested_warehouse,
           COALESCE(
               MAX(CASE WHEN r.event='selected' THEN r.warehouse END),
               MAX(CASE WHEN r.event='found' THEN r.warehouse END),
               s.warehouse) AS actual_warehouse,
           CASE WHEN SUM(CASE WHEN r.event='withdrawn' THEN 1 ELSE 0 END) > 0
                THEN 'failure'
                WHEN SUM(CASE WHEN r.event IN ('found','selected') THEN 1 ELSE 0 END) > 0
                THEN 'success'
                ELSE 'failure' END AS outcome,
           CASE WHEN SUM(CASE WHEN r.event='withdrawn' THEN 1 ELSE 0 END) > 0
                THEN 'withdrawn'
                WHEN SUM(CASE WHEN r.event IN ('found','selected') THEN 1 ELSE 0 END) > 0
                THEN 'picked'
                WHEN COUNT(r.receipt_id) > 0 THEN 'empty_receipt'
                ELSE 'no_receipt' END AS reason
    FROM raw_events s
    LEFT JOIN replay_receipts r
        ON r.batch_id=s.batch_id AND r.search_id=s.search_id
    WHERE s.kind='search' AND s.tombstone=0 AND s.batch_id=?{touched_searches}
    GROUP BY s.batch_id, s.search_id, s.warehouse
)
"""


class Replayer:
    def __init__(self, store):
        self.store = store

    # ------------------------------------------------------------------ 入库
    def ingest(self, db, batch_id, events):
        """把一批原始事件写入只追加表（含类型化列），返回受理/重复计数。

        已封账批次仍允许追加（迟到回执要留痕），调用方负责不刷新物化表。
        """
        if not isinstance(events, list) or not events:
            raise BusinessError("events must be a non-empty list")
        rows = []
        for index, raw in enumerate(events):
            if not isinstance(raw, dict):
                raise BusinessError(f"event[{index}] must be an object")
            kind = raw.get("kind")
            payload = raw.get("payload", raw)
            if kind == SEARCH_EVENT:
                item = normalize_search(payload)
                typed = (item["search_id"], None, None, item["warehouse"])
            elif kind == RECEIPT_EVENT:
                item = normalize_receipt(payload)
                typed = (item["search_id"], item["receipt_id"], item["event"], item["warehouse"])
            else:
                raise BusinessError(f"event[{index}] kind must be search or receipt")
            fallback = item["search_id"] if kind == SEARCH_EVENT else item["receipt_id"]
            event_id = str(raw.get("event_id") or fallback)
            rows.append((batch_id, event_id, kind, item["occurred_at"],
                         json.dumps(item, ensure_ascii=False, sort_keys=True), *typed))
        accepted_before = db.execute("SELECT COUNT(*) FROM raw_events WHERE batch_id=?",
                                     (batch_id,)).fetchone()[0]
        receipts_before = db.execute(
            "SELECT COUNT(*) FROM raw_events WHERE batch_id=? AND kind='receipt'",
            (batch_id,)).fetchone()[0]
        db.executemany(
            "INSERT OR IGNORE INTO raw_events(batch_id,event_id,kind,occurred_at,payload,"
            "search_id,receipt_id,event,warehouse) VALUES (?,?,?,?,?,?,?,?,?)", rows)
        accepted = db.execute("SELECT COUNT(*) FROM raw_events WHERE batch_id=?",
                              (batch_id,)).fetchone()[0] - accepted_before
        accepted_receipts = db.execute(
            "SELECT COUNT(*) FROM raw_events WHERE batch_id=? AND kind='receipt'",
            (batch_id,)).fetchone()[0] - receipts_before
        db.execute(
            "INSERT INTO batches(batch_id,status) VALUES (?,?) ON CONFLICT(batch_id) DO NOTHING",
            (batch_id, UNSEALED))
        return {"batch_id": batch_id, "accepted": accepted,
                "accepted_receipts": accepted_receipts,
                "duplicates": len(rows) - accepted}

    def apply_incremental(self, db, batch_id, events, raw_receipt_delta=0):
        """增量物化：只重算本块事件触及的搜索，复杂度与块大小挂钩。"""
        touched = {raw.get("payload", raw)["search_id"] for raw in events}
        if not touched:
            return
        db.execute("DELETE FROM staging_touched WHERE batch_id=?", (batch_id,))
        db.executemany("INSERT INTO staging_touched(batch_id,search_id) VALUES (?,?)",
                       [(batch_id, search_id) for search_id in touched])
        try:
            # 变更前：受影响搜索与回执的旧统计，供指标做 delta。
            before = self._touched_stats(db, batch_id)
            db.execute(
                "DELETE FROM replay_receipts WHERE batch_id=? AND search_id IN "
                "(SELECT search_id FROM staging_touched WHERE batch_id=?)",
                (batch_id, batch_id))
            db.execute(
                "DELETE FROM replay_searches WHERE batch_id=? AND search_id IN "
                "(SELECT search_id FROM staging_touched WHERE batch_id=?)",
                (batch_id, batch_id))
            db.execute(
                _DISTINCT_INSERT.format(
                    receipt_filter=_TOUCHED_RECEIPT,
                    valid_filter=_TOUCHED_VALID),
                (batch_id, batch_id, batch_id, batch_id))
            db.execute(
                _STATE_INSERT.format(touched_searches=_TOUCHED_STATE),
                (batch_id, batch_id))
            after = self._touched_stats(db, batch_id)
            self._refresh_counters(db, batch_id)
            self._apply_metrics_delta(db, batch_id, before, after, raw_receipt_delta)
        finally:
            db.execute("DELETE FROM staging_touched WHERE batch_id=?", (batch_id,))

    def _touched_stats(self, db, batch_id):
        """受影响搜索的当前统计；只扫 staging 集合，不触全表。"""
        searches = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN outcome='success' THEN 1 ELSE 0 END),0) "
            "FROM replay_searches WHERE batch_id=? AND search_id IN "
            "(SELECT search_id FROM staging_touched WHERE batch_id=?)",
            (batch_id, batch_id)).fetchone()
        distinct = db.execute(
            "SELECT COUNT(*) FROM replay_receipts WHERE batch_id=? AND search_id IN "
            "(SELECT search_id FROM staging_touched WHERE batch_id=?)",
            (batch_id, batch_id)).fetchone()[0]
        successful = db.execute(
            "SELECT COUNT(*) FROM replay_receipts r JOIN replay_searches s "
            "ON s.batch_id=r.batch_id AND s.search_id=r.search_id "
            "WHERE r.batch_id=? AND r.search_id IN "
            "(SELECT search_id FROM staging_touched WHERE batch_id=?) "
            "AND s.outcome='success' AND r.event IN ('found','selected')",
            (batch_id, batch_id)).fetchone()[0]
        return {"searches": searches[0], "successes": searches[1],
                "distinct": distinct, "successful": successful}

    def _apply_metrics_delta(self, db, batch_id, before, after, raw_receipt_delta):
        """用受影响行的前后差值更新批次指标，避免全表 COUNT。"""
        db.execute(
            "INSERT INTO batch_metrics(batch_id,searches,successes,distinct_receipts,"
            "raw_receipts,successful_receipts) VALUES (?,0,0,0,0,0) "
            "ON CONFLICT(batch_id) DO NOTHING", (batch_id,))
        # raw_receipts 只随有效入库增长（封账前的撤回走全量 rebuild 重算），
        # 因此按本块新增的有效回执数累加即可。
        db.execute(
            "UPDATE batch_metrics SET "
            "searches=searches+?, successes=successes+?, "
            "distinct_receipts=distinct_receipts+?, successful_receipts=successful_receipts+?, "
            "raw_receipts=raw_receipts+? WHERE batch_id=?",
            (after["searches"] - before["searches"],
             after["successes"] - before["successes"],
             after["distinct"] - before["distinct"],
             after["successful"] - before["successful"],
             raw_receipt_delta, batch_id))

    def retract(self, db, event_id):
        """换版/回滚：登记墓碑并置位；受影响未封账批次由服务层重放。"""
        existing = db.execute(
            "SELECT DISTINCT batch_id FROM raw_events WHERE event_id=?",
            (event_id,)).fetchall()
        if not existing:
            raise Missing("event_id is not recorded")
        registered = db.execute(
            "INSERT OR IGNORE INTO retractions(event_id) VALUES (?)", (event_id,)).rowcount == 1
        if registered:
            db.execute("UPDATE raw_events SET tombstone=1 WHERE event_id=? AND tombstone=0",
                       (event_id,))
        return {"event_id": event_id, "retracted": registered,
                "affected_batches": sorted(row["batch_id"] for row in existing)}

    def _rebuild_counters(self, db, batch_id):
        """从 replay_* 物化表全量重建增量计数与批次指标（封账/回滚用）。"""
        db.execute("DELETE FROM warehouse_counters WHERE batch_id=?", (batch_id,))
        # requested 口径：每个搜索都按申请库计；searches 全量，successes 仅成功。
        db.execute(
            "INSERT INTO warehouse_counters(batch_id,warehouse,attribution,searches,successes) "
            "SELECT ?, requested_warehouse, 'requested', COUNT(*), "
            "SUM(CASE WHEN outcome='success' THEN 1 ELSE 0 END) "
            "FROM replay_searches WHERE batch_id=? GROUP BY requested_warehouse",
            (batch_id, batch_id))
        # actual 口径：只有成功搜索按实际取货库计，searches==successes。
        db.execute(
            "INSERT INTO warehouse_counters(batch_id,warehouse,attribution,searches,successes) "
            "SELECT ?, actual_warehouse, 'actual', COUNT(*), COUNT(*) "
            "FROM replay_searches WHERE batch_id=? AND outcome='success' GROUP BY actual_warehouse",
            (batch_id, batch_id))
        self._refresh_metrics(db, batch_id)

    def _refresh_counters(self, db, batch_id):
        """增量后只重算受影响库行：范围限定在 staging_touched 涉及的库。

        依赖 staging_touched（由 apply_incremental 填充）；
        全量重建路径请用 _rebuild_counters。
        """
        affected = [row[0] for row in db.execute(
            "SELECT DISTINCT requested_warehouse FROM replay_searches "
            "WHERE batch_id=? AND search_id IN "
            "(SELECT search_id FROM staging_touched WHERE batch_id=?) "
            "UNION SELECT DISTINCT actual_warehouse FROM replay_searches "
            "WHERE batch_id=? AND actual_warehouse IS NOT NULL AND search_id IN "
            "(SELECT search_id FROM staging_touched WHERE batch_id=?)",
            (batch_id, batch_id, batch_id, batch_id))]
        if not affected:
            return
        placeholders = ",".join("?" for _ in affected)
        db.execute(
            f"DELETE FROM warehouse_counters WHERE batch_id=? AND warehouse IN ({placeholders})",
            (batch_id, *affected))
        db.execute(
            f"INSERT INTO warehouse_counters(batch_id,warehouse,attribution,searches,successes) "
            f"SELECT ?, requested_warehouse, 'requested', COUNT(*), "
            f"SUM(CASE WHEN outcome='success' THEN 1 ELSE 0 END) "
            f"FROM replay_searches WHERE batch_id=? AND requested_warehouse IN ({placeholders}) "
            f"GROUP BY requested_warehouse", (batch_id, batch_id, *affected))
        db.execute(
            f"INSERT INTO warehouse_counters(batch_id,warehouse,attribution,searches,successes) "
            f"SELECT ?, actual_warehouse, 'actual', COUNT(*), COUNT(*) "
            f"FROM replay_searches WHERE batch_id=? AND outcome='success' "
            f"AND actual_warehouse IS NOT NULL AND actual_warehouse IN ({placeholders}) "
            f"GROUP BY actual_warehouse", (batch_id, batch_id, *affected))

    def _refresh_metrics(self, db, batch_id):
        searches = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN outcome='success' THEN 1 ELSE 0 END),0) "
            "FROM replay_searches WHERE batch_id=?", (batch_id,)).fetchone()
        distinct = db.execute(
            "SELECT COUNT(*) FROM replay_receipts WHERE batch_id=?", (batch_id,)).fetchone()[0]
        raw = db.execute(
            "SELECT COUNT(*) FROM raw_events WHERE batch_id=? AND kind='receipt' AND tombstone=0",
            (batch_id,)).fetchone()[0]
        successful = db.execute(
            "SELECT COUNT(*) FROM replay_receipts r JOIN replay_searches s "
            "ON s.batch_id=r.batch_id AND s.search_id=r.search_id "
            "WHERE r.batch_id=? AND s.outcome='success' AND r.event IN ('found','selected')",
            (batch_id,)).fetchone()[0]
        db.execute(
            "INSERT INTO batch_metrics VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(batch_id) DO UPDATE SET searches=excluded.searches, "
            "successes=excluded.successes, distinct_receipts=excluded.distinct_receipts, "
            "raw_receipts=excluded.raw_receipts, successful_receipts=excluded.successful_receipts",
            (batch_id, searches[0], searches[1], distinct, raw, successful))

    # -------------------------------------------------------------- 全量重放
    def rebuild(self, db, batch_id):
        """集合式 SQL 重放一个批次，重建 replay_* 物化表与增量计数。"""
        if db.execute("SELECT 1 FROM batches WHERE batch_id=?", (batch_id,)).fetchone() is None:
            raise Missing("batch does not exist")
        db.execute("DELETE FROM replay_searches WHERE batch_id=?", (batch_id,))
        db.execute("DELETE FROM replay_receipts WHERE batch_id=?", (batch_id,))
        db.execute(_DISTINCT_INSERT.format(receipt_filter="", valid_filter=""),
                   (batch_id, batch_id))
        db.execute(_STATE_INSERT.format(touched_searches=""), (batch_id,))
        self._rebuild_counters(db, batch_id)
        return {"batch_id": batch_id,
                "searches": db.execute(
                    "SELECT COUNT(*) FROM replay_searches WHERE batch_id=?",
                    (batch_id,)).fetchone()[0],
                "distinct_receipts": db.execute(
                    "SELECT COUNT(*) FROM replay_receipts WHERE batch_id=?",
                    (batch_id,)).fetchone()[0]}

    # -------------------------------------------------------------- 增量刷新
    def refresh(self, db, batch_id):
        """未封账批次回读最新结果；封账批次拒绝改写。"""
        batch = db.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        if batch is None:
            raise Missing("batch does not exist")
        if batch["status"] == SEALED:
            raise Conflict("sealed batch is immutable")
        return self.rebuild(db, batch_id)

    # ------------------------------------------------------------------ 封账
    def seal(self, db, batch_id):
        """封账：重放当前全部有效事件并冻结，迟到事件之后无法改数。"""
        batch = db.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        if batch is None:
            raise Missing("batch does not exist")
        if batch["status"] == SEALED:
            return {"batch_id": batch_id, "sealed": False}
        high_water = db.execute("SELECT MAX(seq) AS m FROM raw_events WHERE batch_id=?",
                                (batch_id,)).fetchone()["m"]
        summary = self.rebuild(db, batch_id)  # 同步刷新 replay_*、计数器与 batch_metrics
        metrics = db.execute("SELECT * FROM batch_metrics WHERE batch_id=?",
                             (batch_id,)).fetchone()
        db.execute(
            "INSERT INTO warehouse_snapshots(batch_id,warehouse,searches,successes) "
            "SELECT ?, COALESCE(actual_warehouse, requested_warehouse), COUNT(*), "
            "SUM(CASE WHEN outcome='success' THEN 1 ELSE 0 END) "
            "FROM replay_searches WHERE batch_id=? "
            "GROUP BY COALESCE(actual_warehouse, requested_warehouse)",
            (batch_id, batch_id))
        db.execute("INSERT INTO receipt_snapshots VALUES (?,?,?,?)",
                   (batch_id, metrics["raw_receipts"], metrics["distinct_receipts"],
                    metrics["successful_receipts"]))
        db.execute(
            "UPDATE batches SET status=?, sealed_seq=?, sealed_at=CURRENT_TIMESTAMP WHERE batch_id=?",
            (SEALED, high_water, batch_id))
        return {"batch_id": batch_id, "sealed": True, "sealed_seq": high_water, **summary}

    # -------------------------------------------------------------- 批次视图
    def list_batches(self, db):
        return [dict(row) for row in db.execute(
            "SELECT batch_id,status,sealed_seq,sealed_at FROM batches ORDER BY batch_id")]
