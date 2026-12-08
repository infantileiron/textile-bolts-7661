"""合成 30 万搜索 / 90 万回执规模的压测数据。

数据通过固定随机种子生成，包含空手、撤回、重复回执、搜索库与取货库不一致
等全部口径场景；事件分批流式入库，避免一次性构造大列表抬高内存。
"""

import random
import resource
import time

from app.reporting.schema import SEALED

# 场景比例（可调），合计覆盖成功、空手、撤回三类终态。
EMPTY_RATE = 0.28          # 空手班次比例
WITHDRAW_RATE = 0.06       # 选中后撤回比例
MISMATCH_RATE = 0.22       # 实际取货库与搜索填写库不一致的比例
DUPLICATE_RATE = 0.05      # 同回执号重复投递（入库即去重）的比例
EMPTY_RECEIPT_RATE = 0.5   # 空手班次中仍显式回 empty 回执的比例
EMPTY_RETRY_MAX = 4        # 空手班次供方反复确认无货，最多补发几条不同回执号的 empty


def _warehouses(n):
    return [f"WH-{index:02d}" for index in range(n)]


def generate(searches, receipts, warehouses, rng):
    """生成事件生成器；receipts 为目标回执规模（含重试与重复投递）。"""
    names = _warehouses(warehouses)
    per_search = max(1, receipts // searches)
    made_receipts = 0
    for index in range(searches):
        search_id = f"S-{index:08d}"
        requested = rng.choice(names)
        yield {"kind": "search", "event_id": f"E-S-{index}",
               "payload": {"search_id": search_id, "warehouse": requested,
                           "occurred_at": f"2026-12-08T08:{index % 60:02d}:00"}}
        roll = rng.random()
        if roll < EMPTY_RATE:
            if rng.random() < EMPTY_RECEIPT_RATE:
                # 空手班次：多条不同回执号的 empty，逐次回执口径全部进分母。
                retries = rng.randint(1, EMPTY_RETRY_MAX)
                for offset in range(retries):
                    made_receipts += 1
                    yield {"kind": "receipt", "event_id": f"E-R-{index}-e{offset}",
                           "payload": {"receipt_id": f"R-{index}-e{offset}",
                                       "search_id": search_id, "event": "empty",
                                       "warehouse": None,
                                       "occurred_at": "2026-12-08T09:00:00"}}
            continue
        actual = requested
        if rng.random() < MISMATCH_RATE:
            actual = rng.choice([name for name in names if name != requested])
        count = max(1, int(rng.gauss(per_search, per_search * 0.3)))
        for offset in range(count):
            made_receipts += 1
            event = "found" if offset < count - 1 else "selected"
            receipt_id = f"R-{index}-{offset}"
            yield {"kind": "receipt", "event_id": f"E-R-{index}-{offset}",
                   "payload": {"receipt_id": receipt_id, "search_id": search_id,
                               "event": event,
                               "warehouse": actual if event == "selected" else None,
                               "occurred_at": "2026-12-08T09:00:00"}}
            if rng.random() < DUPLICATE_RATE:
                # 同一业务回执的重复投递：event_id 不同（各自留痕、逐次口径都算），
                # receipt_id 相同（报表去重，replay_receipts 主键只保留最早一条）。
                made_receipts += 1
                yield {"kind": "receipt", "event_id": f"E-R-{index}-{offset}-dup",
                       "payload": {"receipt_id": receipt_id, "search_id": search_id,
                                   "event": event,
                                   "warehouse": actual if event == "selected" else None,
                                   "occurred_at": "2026-12-08T09:00:01"}}
        if roll < EMPTY_RATE + WITHDRAW_RATE:
            made_receipts += 1
            yield {"kind": "receipt", "event_id": f"E-R-{index}-w",
                   "payload": {"receipt_id": f"R-{index}-w", "search_id": search_id,
                               "event": "withdrawn", "warehouse": actual,
                               "occurred_at": "2026-12-08T09:30:00"}}


def _peak_mib():
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux 下 ru_maxrss 单位为 KiB。
    return round(usage / 1024, 1)


def run_benchmark(service, args):
    rng = random.Random(20261208)
    batch_id = "BENCH"
    chunk = []
    chunk_size = 20000
    ingest_started = time.perf_counter()
    raw_receipts = 0
    raw_searches = 0
    for event in generate(args.searches, args.receipts, args.warehouses, rng):
        chunk.append(event)
        if event["kind"] == "search":
            raw_searches += 1
        else:
            raw_receipts += 1
        if len(chunk) >= chunk_size:
            service.ingest(batch_id, chunk)
            chunk.clear()
    if chunk:
        service.ingest(batch_id, chunk)
    ingest_seconds = time.perf_counter() - ingest_started

    # 月底报表关键路径：未封账批次直接读增量计数器/批次指标，不重放原始事件。
    report_started = time.perf_counter()
    report = service.report(batch_id)
    incremental_report_seconds = time.perf_counter() - report_started

    # 全量重放：换版/回滚/审计校验路径，非月底常态路径，单独计时供参考。
    replay_started = time.perf_counter()
    with service.store.transaction(write=True) as db:
        replayed = service.replayer.rebuild(db, batch_id)
    replay_seconds = time.perf_counter() - replay_started

    # 重放后再出报表，验证两条数据路径结果一致。
    rebuilt_report = service.report(batch_id)
    consistent = (rebuilt_report["search_basis"] == report["search_basis"]
                  and rebuilt_report["receipt_basis"] == report["receipt_basis"])

    seal_seconds = None
    if getattr(args, "seal", False):
        seal_started = time.perf_counter()
        service.seal(batch_id)
        seal_seconds = round(time.perf_counter() - seal_started, 3)
        assert service.report(batch_id)["status"] == SEALED

    return {
        "generated": {"searches": raw_searches, "receipts_with_retries": raw_receipts},
        "replayed": replayed,
        "timing_seconds": {
            "ingest": round(ingest_seconds, 3),
            # 达标项：月底汇总（读增量计数）必须在 1 秒内。
            "month_end_report_incremental": round(incremental_report_seconds, 3),
            # 参考项：全量重放是回滚/校验路径，不是月底常态。
            "full_replay_validation": round(replay_seconds, 3),
            "seal": seal_seconds,
        },
        "peak_rss_mib": _peak_mib(),
        "report_totals": {
            "search_basis": report["search_basis"],
            "receipt_basis": report["receipt_basis"],
        },
        "reconciliation": report["reconciliation"],
        "incremental_equals_replayed": consistent,
        "warehouse_count": len(report["warehouses"]),
    }
