"""报表子系统命令行入口。

示例：
  python3 -m app.reporting ingest B01 events.jsonl
  python3 -m app.reporting retract <event_id>
  python3 -m app.reporting seal B01
  python3 -m app.reporting report B01 --basis mixed
  python3 -m app.reporting batches
  python3 -m app.reporting benchmark --searches 300000 --receipts 900000
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from app.errors import BusinessError
from app.jsoncodec import dump
from app.reporting.service import ReportService

DEFAULT_DB = os.environ.get("REPORT_DB", "data/reporting.sqlite3")


def _load_events(path):
    """支持 JSON 数组或 JSONL（每行一个事件），流式读取避免一次性大解析。"""
    handle = sys.stdin if path == "-" else Path(path).open("r", encoding="utf-8")
    try:
        first = handle.read(1)
        if not first:
            raise BusinessError("event file is empty")
        if first == "[":
            data = json.loads(first + handle.read())
            if not isinstance(data, list):
                raise BusinessError("event file must contain a JSON array or JSONL lines")
            yield from data
            return
        for line in [first + handle.readline(), *handle]:
            line = line.strip()
            if line:
                yield json.loads(line)
    finally:
        if handle is not sys.stdin:
            handle.close()


def _print(value):
    print(dump(value))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m app.reporting",
                                     description="按取货库回放找布成功率")
    parser.add_argument("--db", default=DEFAULT_DB, help="报表 SQLite 文件")
    commands = parser.add_subparsers(dest="command", required=True)

    ingest = commands.add_parser("ingest", help="写入一个批次的原始事件")
    ingest.add_argument("batch_id")
    ingest.add_argument("file", help="JSON 数组或 JSONL，- 表示标准输入")

    retract = commands.add_parser("retract", help="换版/回滚：撤销一条已入库事件")
    retract.add_argument("event_id")

    seal = commands.add_parser("seal", help="封账并冻结批次计数")
    seal.add_argument("batch_id")

    report = commands.add_parser("report", help="输出按库成功率报表")
    report.add_argument("batch_id")
    report.add_argument("--basis", choices=("mixed", "requested", "actual"),
                        default="mixed", help="库归属口径，默认 mixed")

    commands.add_parser("batches", help="列出批次与封账状态")

    bench = commands.add_parser("benchmark", help="合成数据并实测回放耗时/内存")
    bench.add_argument("--searches", type=int, default=300_000)
    bench.add_argument("--receipts", type=int, default=900_000)
    bench.add_argument("--warehouses", type=int, default=12)
    bench.add_argument("--seal", action="store_true", help="同时演练封账")

    args = parser.parse_args(argv)
    try:
        service = ReportService(args.db)
        if args.command == "ingest":
            events = list(_load_events(args.file))
            _print(service.ingest(args.batch_id, events))
        elif args.command == "retract":
            _print(service.retract(args.event_id))
        elif args.command == "seal":
            _print(service.seal(args.batch_id))
        elif args.command == "report":
            _print(service.report(args.batch_id, args.basis))
        elif args.command == "batches":
            _print({"batches": service.batches()})
        elif args.command == "benchmark":
            from app.reporting.benchmark import run_benchmark
            started = time.perf_counter()
            _print(run_benchmark(service, args))
            print(f"wall_total={time.perf_counter() - started:.3f}s", file=sys.stderr)
    except BusinessError as error:
        print(dump(error.body()), file=sys.stderr)
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(dump({"error": "configuration", "message": str(error)}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
