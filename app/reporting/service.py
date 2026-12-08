"""报表服务门面：把事务边界和增量重放/封账/查询串起来。"""

from app.reporting.replay import Replayer
from app.reporting.report import build_report
from app.reporting.schema import UNSEALED
from app.reporting.store import ReportStore


class ReportService:
    def __init__(self, database):
        self.store = ReportStore(database)
        self.store.initialize()
        self.replayer = Replayer(self.store)

    def ingest(self, batch_id, events):
        with self.store.transaction(write=True) as db:
            result = self.replayer.ingest(db, batch_id, events)
            row = db.execute("SELECT status FROM batches WHERE batch_id=?",
                             (batch_id,)).fetchone()
            frozen = row is not None and row["status"] == "sealed"
            if not frozen:
                self.replayer.apply_incremental(
                    db, batch_id, events,
                    raw_receipt_delta=result["accepted_receipts"])
            result["frozen"] = frozen
            return result

    def retract(self, event_id):
        with self.store.transaction(write=True) as db:
            result = self.replayer.retract(db, event_id)
            # 只全量重放仍未封账的受影响批次；封账批次的冻结数字保持不变。
            for other in result["affected_batches"]:
                row = db.execute("SELECT status FROM batches WHERE batch_id=?",
                                 (other,)).fetchone()
                if row is not None and row["status"] == UNSEALED:
                    self.replayer.rebuild(db, other)
            return result

    def seal(self, batch_id):
        with self.store.transaction(write=True) as db:
            return self.replayer.seal(db, batch_id)

    def report(self, batch_id, basis="mixed"):
        with self.store.transaction() as db:
            return build_report(db, batch_id, basis)

    def batches(self):
        with self.store.transaction() as db:
            return self.replayer.list_batches(db)
