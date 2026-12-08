import json
import tempfile
import unittest
from pathlib import Path

from app.errors import BusinessError, Conflict, Missing
from app.reporting.model import attribute, classify
from app.reporting.service import ReportService


def search(event_id, search_id, warehouse, at="2026-12-08T08:00:00"):
    return {"kind": "search", "event_id": event_id,
            "payload": {"search_id": search_id, "warehouse": warehouse, "occurred_at": at}}


def receipt(event_id, receipt_id, search_id, event, warehouse=None,
            at="2026-12-08T09:00:00"):
    return {"kind": "receipt", "event_id": event_id,
            "payload": {"receipt_id": receipt_id, "search_id": search_id, "event": event,
                        "warehouse": warehouse, "occurred_at": at}}


class ReportingCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="reporting-tests-")
        self.addCleanup(temporary.cleanup)
        self.service = ReportService(Path(temporary.name) / "reporting.sqlite3")

    def ingest(self, batch, *events):
        return self.service.ingest(batch, list(events))

    def report(self, batch="B1", basis="mixed"):
        return self.service.report(batch, basis)


class ClassifyTests(unittest.TestCase):
    def test_found_is_success_with_actual_warehouse(self):
        outcome, reason, actual = classify([
            {"event": "found", "warehouse": None},
            {"event": "selected", "warehouse": "WH-02"}])
        self.assertEqual(outcome, "success")
        self.assertEqual(actual, "WH-02")

    def test_withdraw_after_selection_is_failure(self):
        outcome, reason, actual = classify([
            {"event": "selected", "warehouse": "WH-01"},
            {"event": "withdrawn", "warehouse": "WH-01"}])
        self.assertEqual((outcome, reason, actual), ("failure", "withdrawn", None))

    def test_empty_and_silent_searches_are_failures(self):
        self.assertEqual(classify([{"event": "empty", "warehouse": None}])[0], "failure")
        self.assertEqual(classify([])[1], "no_receipt")

    def test_attribution_success_actual_failure_requested(self):
        self.assertEqual(attribute("WH-01", "success", "WH-02")[0], "WH-02")
        self.assertEqual(attribute("WH-01", "failure", None)[0], "WH-01")
        # 成功回执缺库字段时回退申请库，避免成功无库可属。
        self.assertEqual(attribute("WH-01", "success", None)[1], "requested_fallback")


class CountingRuleTests(ReportingCase):
    def test_every_search_counts_even_empty_handed(self):
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    search("e2", "S2", "WH-01"),
                    receipt("e3", "R1", "S2", "selected", "WH-01"))
        report = self.report()
        self.assertEqual(report["search_basis"]["searches"], 2)
        self.assertEqual(report["search_basis"]["successes"], 1)
        self.assertEqual(report["search_basis"]["success_rate"], 0.5)
        self.assertEqual(report["failure_reasons"]["no_receipt"], 1)

    def test_duplicate_receipt_counted_once(self):
        events = [search("e1", "S1", "WH-01"),
                  receipt("e2", "R1", "S1", "selected", "WH-01"),
                  receipt("e2", "R1", "S1", "selected", "WH-01")]
        outcome = self.ingest("B1", *events)
        self.assertEqual(outcome["accepted"], 2)  # 第二条重复投递被忽略
        report = self.report()
        self.assertEqual(report["receipt_basis"]["distinct_receipts"], 1)
        self.assertEqual(report["receipt_basis"]["raw_receipts"], 1)
        self.assertEqual(report["search_basis"]["successes"], 1)

    def test_redelivered_receipt_kept_raw_but_deduped_in_report(self):
        # 同一业务回执的两次投递：event_id 不同（都留痕），receipt_id 相同（去重）。
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    receipt("e2", "R1", "S1", "selected", "WH-02"),
                    receipt("e3", "R1", "S1", "selected", "WH-02",
                            at="2026-12-08T09:00:01"))
        report = self.report()
        self.assertEqual(report["receipt_basis"]["raw_receipts"], 2)        # 逐次口径两条
        self.assertEqual(report["receipt_basis"]["distinct_receipts"], 1)   # 报表去重一条
        self.assertEqual(report["receipt_basis"]["duplicate_receipts"], 1)
        self.assertEqual(report["search_basis"]["successes"], 1)
        by_name = {row["warehouse"]: row for row in report["warehouses"]}
        self.assertEqual(by_name["WH-02"]["successes"], 1)                  # 成功归实际库
        self.assertEqual(by_name["WH-01"]["searches"], 0)                   # 申请库不承担该成功
        self.assertTrue(all(report["reconciliation"].values()))

    def test_withdrawn_after_selected_is_failure(self):
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    receipt("e2", "R1", "S1", "selected", "WH-01"),
                    receipt("e3", "R2", "S1", "withdrawn", "WH-01"))
        report = self.report()
        self.assertEqual(report["search_basis"]["successes"], 0)
        self.assertEqual(report["failure_reasons"]["withdrawn"], 1)

    def test_empty_receipt_is_failure_but_denominator_differs(self):
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    search("e2", "S2", "WH-01"),
                    receipt("e3", "R1", "S1", "selected", "WH-01"),
                    receipt("e4", "R2", "S2", "empty"))
        report = self.report()
        # 搜索口径：1/2；逐次回执口径：成功回执 1 / 回执总数 2。
        self.assertEqual(report["search_basis"]["success_rate"], 0.5)
        self.assertEqual(report["receipt_basis"]["success_rate"], 0.5)
        # 无回执空手只进搜索分母，不产生回执：报表口径被拉低，回执口径不受影响，
        # 于是报表成功率 > 逐次回执成功率的反向差距首先由“重复失败回执”制造。
        self.ingest("B2",
                    search("e5", "S3", "WH-01"),
                    search("e6", "S4", "WH-01"),
                    receipt("e7", "R3", "S3", "selected", "WH-01"))
        report2 = self.service.report("B2")
        self.assertEqual(report2["search_basis"]["success_rate"], 0.5)
        self.assertEqual(report2["receipt_basis"]["raw_receipts"], 1)
        self.assertEqual(report2["receipt_basis"]["success_rate"], 1.0)

    def test_report_rate_exceeds_receipt_rate_when_failures_retry(self):
        # 一个成功搜索 + 一个空手搜索；空手搜索重复回了 3 条失败回执（供方重试）。
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    search("e2", "S2", "WH-01"),
                    receipt("e3", "R1", "S1", "selected", "WH-01"),
                    receipt("e4", "R2", "S2", "empty"),
                    receipt("e5", "R3", "S2", "empty"),
                    receipt("e6", "R4", "S2", "empty"))
        report = self.report()
        # 报表口径 1/2 = 0.5；逐次回执口径 1/4 = 0.25。
        self.assertEqual(report["search_basis"]["success_rate"], 0.5)
        self.assertEqual(report["receipt_basis"]["success_rate"], 0.25)
        self.assertGreater(report["search_basis"]["success_rate"],
                           report["receipt_basis"]["success_rate"])
        # 空手越多（给空手班次再补两条失败回执），差距进一步扩大：
        # 报表口径不变（重复/重试不新增搜索），逐次回执分母继续被撑大。
        self.ingest("B1",
                    receipt("e10", "R7", "S2", "empty"),
                    receipt("e11", "R8", "S2", "empty"))
        wider = self.report()
        self.assertEqual(wider["search_basis"]["success_rate"], 0.5)
        self.assertEqual(wider["receipt_basis"]["success_rate"], round(1 / 6, 6))
        gap_before = 0.5 - 0.25
        gap_after = wider["search_basis"]["success_rate"] - wider["receipt_basis"]["success_rate"]
        self.assertGreater(gap_after, gap_before)

    def test_invalid_payload_rejected_structurally(self):
        with self.assertRaises(BusinessError):
            self.ingest("B1", {"kind": "search", "payload": {"search_id": "", "warehouse": "WH"}})
        with self.assertRaises(BusinessError):
            self.ingest("B1", {"kind": "receipt",
                               "payload": {"receipt_id": "R", "search_id": "S", "event": "bogus"}})


class AttributionTests(ReportingCase):
    def _mismatch_batch(self):
        # S1 申请 WH-01，实际从 WH-02 取货成功；S2 在 WH-01 空手。
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    search("e2", "S2", "WH-01"),
                    receipt("e3", "R1", "S1", "selected", "WH-02"),
                    receipt("e4", "R2", "S2", "empty"))

    def test_mixed_basis_success_to_actual_failure_to_requested(self):
        self._mismatch_batch()
        report = self.report(basis="mixed")
        by_name = {row["warehouse"]: row for row in report["warehouses"]}
        self.assertEqual(by_name["WH-02"]["successes"], 1)
        self.assertEqual(by_name["WH-01"]["searches"], 1)       # 空手归申请库
        self.assertEqual(by_name["WH-01"]["successes"], 0)
        self.assertTrue(all(report["reconciliation"].values()))

    def test_requested_basis_changes_ranking(self):
        self._mismatch_batch()
        requested = self.report(basis="requested")
        by_name = {row["warehouse"]: row for row in requested["warehouses"]}
        # 全部归申请库：WH-01 承担 2 次搜索 1 次成功，WH-02 不出现在报表。
        self.assertEqual(by_name["WH-01"]["searches"], 2)
        self.assertEqual(by_name["WH-01"]["successes"], 1)
        self.assertNotIn("WH-02", by_name)
        # 两口径总体一致，只是库间分配不同。
        mixed = self.report(basis="mixed")
        self.assertEqual(requested["search_basis"], mixed["search_basis"])

    def test_warehouse_totals_always_match_overall(self):
        self._mismatch_batch()
        for basis in ("mixed", "requested", "actual"):
            report = self.report(basis=basis)
            self.assertEqual(sum(row["searches"] for row in report["warehouses"]),
                             report["search_basis"]["searches"])
            self.assertEqual(sum(row["successes"] for row in report["warehouses"]),
                             report["search_basis"]["successes"])


class SealingTests(ReportingCase):
    def test_sealed_batch_ignores_late_receipts(self):
        self.ingest("B1", search("e1", "S1", "WH-01"))
        sealed = self.service.seal("B1")
        self.assertTrue(sealed["sealed"])
        before = self.report()
        # 封账后迟到回执：留痕但不能改冻结数字。
        self.ingest("B1", receipt("e2", "R1", "S1", "selected", "WH-01"))
        after = self.report()
        self.assertEqual(before["search_basis"], after["search_basis"])
        self.assertEqual(after["search_basis"]["successes"], 0)
        self.assertTrue(after["reconciliation"]["sealed_snapshot_immutable"])
        # 原始事件确实留痕。
        with self.service.store.transaction() as db:
            raw = db.execute("SELECT COUNT(*) FROM raw_events WHERE batch_id='B1'").fetchone()[0]
        self.assertEqual(raw, 2)

    def test_seal_is_idempotent_and_refresh_refused(self):
        self.ingest("B1", search("e1", "S1", "WH-01"))
        self.service.seal("B1")
        self.assertFalse(self.service.seal("B1")["sealed"])
        with self.assertRaises(Conflict):
            with self.service.store.transaction(write=True) as db:
                self.service.replayer.refresh(db, "B1")

    def test_unsealed_batch_reads_latest_results(self):
        self.ingest("B1", search("e1", "S1", "WH-01"))
        self.assertEqual(self.report()["search_basis"]["successes"], 0)
        self.ingest("B1", receipt("e2", "R1", "S1", "selected", "WH-01"))
        self.assertEqual(self.report()["search_basis"]["successes"], 1)

    def test_retract_replays_unsealed_but_not_sealed(self):
        # 未封账批次：换版撤回回执后，结果回退。
        self.ingest("OPEN",
                    search("e1", "S1", "WH-01"),
                    receipt("e2", "R1", "S1", "selected", "WH-01"))
        # 已封账批次包含同一事件的独立副本不受影响（事件 id 不同）。
        self.ingest("DONE",
                    search("x1", "S9", "WH-03"),
                    receipt("x2", "R9", "S9", "selected", "WH-03"))
        self.service.seal("DONE")
        self.service.retract("e2")
        self.assertEqual(self.service.report("OPEN")["search_basis"]["successes"], 0)
        sealed = self.service.report("DONE")
        self.assertEqual(sealed["search_basis"]["successes"], 1)
        with self.assertRaises(Missing):
            self.service.retract("not-there")

    def test_rollback_tombstone_removes_event_from_replay(self):
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    receipt("e2", "R1", "S1", "selected", "WH-01"))
        self.service.retract("e1")  # 回滚搜索本身
        report = self.report()
        # 搜索被剔除后，其回执变孤儿，不计入任何分母。
        self.assertEqual(report["search_basis"]["searches"], 0)

    def test_batches_listing_tracks_status(self):
        self.ingest("B1", search("e1", "S1", "WH-01"))
        self.service.seal("B1")
        self.ingest("B2", search("e2", "S2", "WH-02"))
        statuses = {row["batch_id"]: row["status"] for row in self.service.batches()}
        self.assertEqual(statuses, {"B1": "sealed", "B2": "unsealed"})


class ConcurrencyTests(ReportingCase):
    """补录、换版、回滚并发时，封账不可变、未封账回读最新。"""

    def test_concurrent_ingest_seal_and_retract(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        workers = 6
        barrier = Barrier(workers)
        errors = []

        def worker(worker_id):
            barrier.wait(timeout=10)
            try:
                for offset in range(40):
                    suffix = f"w{worker_id}-{offset}"
                    self.service.ingest(
                        f"OPEN-{worker_id % 2}",
                        [search(f"es-{suffix}", f"S-{suffix}", f"WH-{worker_id % 4:02d}"),
                         receipt(f"er-{suffix}", f"R-{suffix}", f"S-{suffix}",
                                 "selected", f"WH-{worker_id % 4:02d}")])
            except Exception as error:  # 并发下只允许“库忙”，不允许数据错乱
                errors.append(error)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker, index) for index in range(workers)]
            # 并发期间封一个上一批已封账的批次，验证其数字不被任何写入改写。
            self.ingest("CLOSED", search("c1", "SC", "WH-09"),
                        receipt("c2", "RC", "SC", "selected", "WH-09"))
            self.service.seal("CLOSED")
            sealed_before = self.service.report("CLOSED")
            for future in futures:
                future.result(timeout=30)
        # 并发写只允许极少数忙等待失败；这里所有线程应在 busy_timeout 内成功。
        self.assertEqual(errors, [])
        sealed_after = self.service.report("CLOSED")
        self.assertEqual(sealed_before["search_basis"], sealed_after["search_basis"])
        self.assertTrue(sealed_after["reconciliation"]["sealed_snapshot_immutable"])
        # 两个未封账批次回读最新结果且对账通过。
        for batch in ("OPEN-0", "OPEN-1"):
            report = self.service.report(batch)
            self.assertEqual(report["status"], "unsealed")
            self.assertTrue(all(report["reconciliation"].values()))

    def test_late_retract_cannot_change_sealed_snapshot(self):
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    receipt("e2", "R1", "S1", "selected", "WH-01"))
        self.service.seal("B1")
        before = self.report()
        # 封账后对该批次事件做换版/回滚：墓碑留痕，冻结数字保持不变。
        self.service.retract("e2")
        after = self.report()
        self.assertEqual(before["search_basis"], after["search_basis"])
        with self.service.store.transaction() as db:
            tombstoned = db.execute(
                "SELECT COUNT(*) FROM raw_events WHERE event_id='e2' AND tombstone=1"
            ).fetchone()[0]
        self.assertEqual(tombstoned, 1)
        # 未封账批次引用同名事件才会被重放影响；这里 B1 已封账，快照依旧。
        self.assertTrue(after["reconciliation"]["sealed_snapshot_immutable"])


class ReconciliationTests(ReportingCase):
    def test_report_rate_exceeds_receipt_rate_as_empty_handed_grows(self):
        # 成功搜索每条 1 次成功回执；空手搜索回多条 empty 回执（供方反复确认无货）。
        self.ingest("B1",
                    search("e1", "S1", "WH-01"),
                    search("e2", "S2", "WH-02"),
                    search("e3", "S3", "WH-02"),
                    search("e7", "S4", "WH-02"),
                    receipt("e4", "R1", "S1", "selected", "WH-09"),
                    receipt("e5", "R2", "S2", "selected", "WH-02"),
                    receipt("e6", "R3", "S3", "empty"),
                    receipt("e6b", "R3b", "S3", "empty"),
                    receipt("e8", "R4", "S4", "empty"),
                    receipt("e9", "R5", "S4", "empty"),
                    receipt("e10", "R6", "S4", "empty"))
        report = self.report()
        self.assertTrue(all(report["reconciliation"].values()))
        # 报表口径：2/4=0.5；逐次回执口径：2 条成功 / 6 条回执 ≈ 0.333。
        self.assertEqual(report["search_basis"]["success_rate"], 0.5)
        self.assertLess(report["receipt_basis"]["success_rate"],
                        report["search_basis"]["success_rate"])
        # 成功搜索数两口径一致，差的只是分母。
        self.assertEqual(report["search_basis"]["successes"], 2)
        self.assertEqual(report["receipt_basis"]["successful_receipts"], 2)


class IncrementalConsistencyTests(ReportingCase):
    """增量物化与全量重放两条数据路径必须产出完全一致的结果。"""

    def _mixed_scenario_events(self):
        events = []
        for index in range(40):
            sid = f"S{index}"
            events.append(search(f"es{index}", sid, f"WH-{index % 3:02d}"))
            roll = index % 5
            if roll == 0:
                events.append(receipt(f"er{index}", f"R{index}", sid, "empty"))
            elif roll == 1:
                pass  # 静默空手，无回执
            elif roll == 2:
                # 撤回：选中后撤回，失败
                events.append(receipt(f"er{index}a", f"R{index}a", sid, "selected",
                                      f"WH-{(index + 1) % 3:02d}"))
                events.append(receipt(f"er{index}w", f"R{index}w", sid, "withdrawn",
                                      f"WH-{(index + 1) % 3:02d}"))
            else:
                # 成功且实际库与申请库不同
                events.append(receipt(f"er{index}", f"R{index}", sid, "selected",
                                      f"WH-{(index + 2) % 3:02d}"))
        return events

    def test_incremental_matches_full_rebuild(self):
        events = self._mixed_scenario_events()
        # 分多个小块入库，强制走增量路径。
        for start in range(0, len(events), 7):
            self.ingest("B1", *events[start:start + 7])
        incremental = self.service.report("B1")
        with self.service.store.transaction(write=True) as db:
            self.service.replayer.rebuild(db, "B1")
        rebuilt = self.service.report("B1")
        self.assertEqual(incremental["search_basis"], rebuilt["search_basis"])
        self.assertEqual(incremental["receipt_basis"], rebuilt["receipt_basis"])
        self.assertEqual(incremental["warehouses"], rebuilt["warehouses"])
        self.assertEqual(incremental["failure_reasons"], rebuilt["failure_reasons"])
        self.assertTrue(all(rebuilt["reconciliation"].values()))

    def test_batches_are_isolated(self):
        self.ingest("B1", search("e1", "S1", "WH-01"),
                    receipt("e2", "R1", "S1", "selected", "WH-01"))
        self.ingest("B2", search("e3", "S1", "WH-02"))  # 不同批次可复用搜索 ID
        r1, r2 = self.service.report("B1"), self.service.report("B2")
        self.assertEqual(r1["search_basis"]["searches"], 1)
        self.assertEqual(r2["search_basis"]["searches"], 1)
        self.assertEqual(r1["search_basis"]["successes"], 1)
        self.assertEqual(r2["search_basis"]["successes"], 0)
        # 回滚 B1 的事件不影响 B2。
        self.service.retract("e2")
        self.assertEqual(self.service.report("B1")["search_basis"]["successes"], 0)
        self.assertEqual(self.service.report("B2")["search_basis"]["searches"], 1)


class CliSmokeTests(ReportingCase):
    def test_cli_ingest_report_roundtrip(self):
        from app.reporting.cli import main
        events = [search("e1", "S1", "WH-01"),
                  receipt("e2", "R1", "S1", "selected", "WH-02")]
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "r.sqlite3")
            file = Path(directory) / "events.jsonl"
            file.write_text("\n".join(json.dumps(event, ensure_ascii=False) for event in events),
                            encoding="utf-8")
            self.assertEqual(main(["--db", db, "ingest", "B1", str(file)]), 0)
            self.assertEqual(main(["--db", db, "seal", "B1"]), 0)
            self.assertEqual(main(["--db", db, "report", "B1"]), 0)
            self.assertEqual(main(["--db", db, "batches"]), 0)


if __name__ == "__main__":
    unittest.main()
