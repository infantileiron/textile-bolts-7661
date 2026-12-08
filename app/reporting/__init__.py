"""按取货库回放找布回执并汇总成功率的独立报表子包。

只依赖标准库，使用独立的 SQLite 数据库文件，与目录服务的主库互不影响。

口径（见 docs/reporting.md）：
- 每次搜索都计入分母，空手班次也在总数内。
- 回执按 (搜索ID, 回执ID) 去重；选中后撤回算失败。
- 成功搜索归实际取货库；空手/撤回等失败搜索归搜索时填写的库。
- 已封账批次以冻结快照为准，迟到回执、换版、回滚都不能改其数字。
"""

from app.reporting.model import RECEIPT_EVENTS
from app.reporting.replay import Replayer
from app.reporting.report import build_report, reconcile
from app.reporting.schema import SEALED, UNSEALED
from app.reporting.store import ReportStore

__all__ = [
    "RECEIPT_EVENTS",
    "SEALED",
    "UNSEALED",
    "Replayer",
    "ReportStore",
    "build_report",
    "reconcile",
]
