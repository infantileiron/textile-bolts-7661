"""独立 SQLite 连接与事务管理，风格与主库 app.db 一致（WAL + 忙等待）。"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.errors import Unavailable
from app.reporting.schema import SCHEMA, VERSION


class ReportStore:
    def __init__(self, path):
        self.path = Path(path)

    def connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        # WAL + NORMAL：批量补录吞吐优先，崩溃安全仍由 WAL 保证。
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA temp_store=MEMORY")
        # 回放聚合页缓存上限约 40 MiB；叠加 Python 常驻与临时表后峰值仍低于 160 MiB。
        db.execute("PRAGMA cache_size=-40960")
        return db

    def initialize(self):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with self.transaction(write=True, prepare=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise Unavailable("Reporting database was written by a newer version")
            if version != VERSION:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute(f"PRAGMA user_version={VERSION}")

    @contextmanager
    def transaction(self, write=False, prepare=False):
        try:
            db = self.connect()
        except sqlite3.Error as error:
            raise Unavailable("Reporting database cannot be opened") from error
        try:
            if prepare:
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except sqlite3.OperationalError as error:
            db.rollback()
            raise Unavailable("Reporting database is busy or unavailable") from error
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
