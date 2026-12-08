"""事件载荷校验与搜索终态判定。

校验保持轻量、无 I/O，便于入库前逐行调用；重放规则集中在本模块，
保证全量重放、增量刷新和封账快照走同一套口径。
"""

from app.errors import BusinessError
from app.reporting.schema import RECEIPT_EVENTS, RECEIPT_EVENT, SEARCH_EVENT

# 终态原因，便于报表解释失败构成。
REASON_SUCCESS = "picked"
REASON_WITHDRAWN = "withdrawn"
REASON_EMPTY_RECEIPT = "empty_receipt"
REASON_NO_RECEIPT = "no_receipt"

OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"


def _text(value, name, maximum=80):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise BusinessError(f"{name} must be a 1-{maximum} character string")
    if any(ord(ch) < 32 for ch in value):
        raise BusinessError(f"{name} contains a control character")
    return value.strip()


def normalize_search(payload):
    """校验搜索事件，返回 (search_id, requested_warehouse, occurred_at)。"""
    if not isinstance(payload, dict):
        raise BusinessError("search event must be an object")
    search_id = _text(payload.get("search_id"), "search_id")
    warehouse = _text(payload.get("warehouse"), "warehouse", 40)
    occurred_at = _text(payload.get("occurred_at"), "occurred_at", 40)
    return {
        "kind": SEARCH_EVENT,
        "search_id": search_id,
        "warehouse": warehouse,
        "occurred_at": occurred_at,
    }


def normalize_receipt(payload):
    """校验收据事件。warehouse 为该回执对应的实际库，可空（空手时通常为空）。"""
    if not isinstance(payload, dict):
        raise BusinessError("receipt event must be an object")
    receipt_id = _text(payload.get("receipt_id"), "receipt_id")
    search_id = _text(payload.get("search_id"), "search_id")
    event = payload.get("event")
    if event not in RECEIPT_EVENTS:
        raise BusinessError(f"event must be one of {','.join(RECEIPT_EVENTS)}")
    warehouse = payload.get("warehouse")
    if warehouse is not None:
        warehouse = _text(warehouse, "warehouse", 40)
    occurred_at = _text(payload.get("occurred_at"), "occurred_at", 40)
    return {
        "kind": RECEIPT_EVENT,
        "receipt_id": receipt_id,
        "search_id": search_id,
        "event": event,
        "warehouse": warehouse,
        "occurred_at": occurred_at,
    }


def classify(receipt_events):
    """根据一个搜索去重后的全部回执判定终态。

    入参为按到达顺序排列的回执列表（已按 receipt_id 去重），每项至少含
    event 与 warehouse 字段。返回 (outcome, reason, actual_warehouse)。

    规则：
    - 出现 withdrawn（选中后撤回）即失败，优先级最高；
    - 否则存在 found/selected 且未撤回，记成功；
    - 仅有 empty 回执或没有任何回执，记失败（空手计入分母）。
    """
    selected_warehouse = None
    found_warehouse = None
    saw_found_like = False
    for receipt in receipt_events:
        event = receipt["event"]
        if event == "withdrawn":
            return OUTCOME_FAILURE, REASON_WITHDRAWN, None
        if event == "selected":
            saw_found_like = True
            selected_warehouse = selected_warehouse or receipt.get("warehouse")
        elif event == "found":
            saw_found_like = True
            found_warehouse = found_warehouse or receipt.get("warehouse")
    if saw_found_like:
        actual = selected_warehouse or found_warehouse
        return OUTCOME_SUCCESS, REASON_SUCCESS, actual
    if receipt_events:
        return OUTCOME_FAILURE, REASON_EMPTY_RECEIPT, None
    return OUTCOME_FAILURE, REASON_NO_RECEIPT, None


def attribute(requested_warehouse, outcome, actual_warehouse):
    """库归属口径：成功归实际取货库，失败归搜索时填写的库。

    成功回执确实缺库字段时回退到申请库，并在报表中以 basis 标明。
    """
    if outcome == OUTCOME_SUCCESS:
        return actual_warehouse or requested_warehouse, \
            "actual" if actual_warehouse else "requested_fallback"
    return requested_warehouse, "requested"
