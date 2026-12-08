"""报表库表结构与事件类型定义。

原始事件表只追加（append-only），除 JSON 留痕外同时落类型化列，使回放全部
走真实列上的索引聚合，不依赖 json_extract 或窗口函数；任何修正通过墓碑
（retractions 登记、raw_events.tombstone 置位）表达，重放结果确定且幂等。
"""

VERSION = 5

# 原始事件种类。
SEARCH_EVENT = "search"
RECEIPT_EVENT = "receipt"
EVENT_KINDS = (SEARCH_EVENT, RECEIPT_EVENT)

# 回执事件类型。
# found：供方回执找到布；selected：师傅选中；withdrawn：选中后撤回；
# empty：供方回执空手（显式空手回执；没有任何回执的搜索同样按空手处理）。
RECEIPT_EVENTS = ("found", "selected", "withdrawn", "empty")

# 批次封账状态。
UNSEALED = "unsealed"
SEALED = "sealed"

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('search','receipt')),
    occurred_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    -- 两类事件共用的类型化列；搜索事件用 search_id/warehouse，
    -- 回执事件额外用 receipt_id/event，warehouse 为实际取货库（空手可空）。
    search_id TEXT,
    receipt_id TEXT,
    event TEXT,
    warehouse TEXT,
    -- 换版/回滚以补偿事件表达：tombstone=1 的事件在重放时整体剔除。
    tombstone INTEGER NOT NULL DEFAULT 0 CHECK(tombstone IN (0,1)),
    -- 事件投递唯一（同一回执的重复投递有各自的 event_id）；
    -- 业务回执的“重复只算一次”由 replay_receipts 的主键 (batch,search,receipt) 保证。
    UNIQUE (event_id)
);
-- 墓碑登记表：每个事件最多被撤销一次，重放用 tombstone 位快速过滤。
CREATE TABLE IF NOT EXISTS retractions (
    event_id TEXT PRIMARY KEY,
    retracted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS raw_events_batch ON raw_events(batch_id, seq);
CREATE INDEX IF NOT EXISTS raw_events_event ON raw_events(event_id);
-- 回放覆盖索引：只含重放所需列，聚合查询无需回表。
CREATE INDEX IF NOT EXISTS raw_receipt_cover
    ON raw_events(batch_id, search_id, receipt_id, event, warehouse)
    WHERE kind='receipt' AND tombstone=0;
CREATE INDEX IF NOT EXISTS raw_search_cover
    ON raw_events(batch_id, search_id, warehouse)
    WHERE kind='search' AND tombstone=0;

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('unsealed','sealed')),
    sealed_seq INTEGER,
    sealed_at TEXT
);

-- 封账时冻结的每库计数；封账后任何迟到事件都不得再写入本表。
CREATE TABLE IF NOT EXISTS warehouse_snapshots (
    batch_id TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    searches INTEGER NOT NULL,
    successes INTEGER NOT NULL,
    PRIMARY KEY (batch_id, warehouse)
);
CREATE TABLE IF NOT EXISTS receipt_snapshots (
    batch_id TEXT PRIMARY KEY,
    raw_receipts INTEGER NOT NULL,
    distinct_receipts INTEGER NOT NULL,
    successful_receipts INTEGER NOT NULL
);

-- 去重后的有效回执流水（重放产物）。主键天然实现“重复回执只算一次”，
-- 按 seq 顺序 INSERT OR IGNORE，最早一条胜出。
CREATE TABLE IF NOT EXISTS replay_receipts (
    batch_id TEXT NOT NULL,
    search_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    event TEXT NOT NULL,
    warehouse TEXT,
    PRIMARY KEY (batch_id, search_id, receipt_id)
);

-- 重放后的搜索终态（重放产物）。
CREATE TABLE IF NOT EXISTS replay_searches (
    batch_id TEXT NOT NULL,
    search_id TEXT NOT NULL,
    requested_warehouse TEXT NOT NULL,
    actual_warehouse TEXT,
    outcome TEXT NOT NULL CHECK(outcome IN ('success','failure')),
    reason TEXT NOT NULL,
    PRIMARY KEY (batch_id, search_id)
);

CREATE INDEX IF NOT EXISTS replay_searches_batch ON replay_searches(batch_id);
CREATE INDEX IF NOT EXISTS replay_receipts_batch ON replay_receipts(batch_id, search_id);

-- 增量计数（未封账批次的活口径）：每次补录/撤回只 upsert 受影响的库行，
-- 月底报表直接对这张小表求和，无需重放全部事件。
-- attribution='actual' 行只承载成功搜索；'requested' 行承载全部搜索（失败按申请库）。
CREATE TABLE IF NOT EXISTS warehouse_counters (
    batch_id TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    attribution TEXT NOT NULL CHECK(attribution IN ('actual','requested')),
    searches INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, warehouse, attribution)
);
CREATE INDEX IF NOT EXISTS warehouse_counters_batch ON warehouse_counters(batch_id);

-- 批次级活指标：随每次增量物化刷新，月底直接读取，不扫原始事件。
CREATE TABLE IF NOT EXISTS batch_metrics (
    batch_id TEXT PRIMARY KEY,
    searches INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0,
    distinct_receipts INTEGER NOT NULL DEFAULT 0,
    raw_receipts INTEGER NOT NULL DEFAULT 0,
    successful_receipts INTEGER NOT NULL DEFAULT 0
);

-- 增量物化的暂存区：承载本块触及的搜索，普通表以便跨事务复用、免去反复 DDL。
CREATE TABLE IF NOT EXISTS staging_touched (
    batch_id TEXT NOT NULL,
    search_id TEXT NOT NULL,
    PRIMARY KEY (batch_id, search_id)
);
CREATE INDEX IF NOT EXISTS staging_touched_batch ON staging_touched(batch_id);
"""
