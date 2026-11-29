"""离线补测与点位核销 API：导入、补正、核销、迟到读数、复查。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from app.schemas import ActionPayload
from app.services import supplement

router = APIRouter(prefix="/api/supplement", tags=["离线补测与核销"])


# ---- 离线补测表 ----

@router.post("/import")
def import_table(payload: dict[str, Any]) -> dict[str, Any]:
    """导入一张离线补测表；同一张表重传不产生重复读数。"""
    return supplement.import_offline_table(payload)


@router.get("/batches")
def batches() -> dict[str, Any]:
    """已有补测批次、逐行归属结果与待补正行。"""
    return supplement.list_batches()


@router.get("/batches/{batch_id}")
def batch_detail(batch_id: int) -> dict[str, Any]:
    from app.store import store

    batch = store.find(supplement.BATCH_TABLE, batch_id)
    if batch is None:
        return {"ok": False, "message": f"补测批次 {batch_id} 不存在"}
    return {"ok": True, "batch": batch, "rows": supplement._batch_rows(batch)}


@router.post("/rows/{row_id}/correct")
def correct_row(row_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """未通过归属核对的行补正后单独重入。"""
    values = payload.get("values") if isinstance(payload.get("values"), dict) else payload
    return supplement.correct_rejected_row(row_id, values)


# ---- 凭据与读数 ----

@router.get("/vouchers")
def vouchers() -> dict[str, Any]:
    return supplement.list_vouchers()


@router.get("/pending-logs")
def pending_logs() -> dict[str, Any]:
    """仍预留待测项目的巡检记录。"""
    from app.store import store

    items = [
        row for row in store.rows("inspect_log")
        if row.get("待测项目") and row.get("待测状态") == supplement.PENDING_CLEARED
    ]
    return {"total": len(items), "items": items}


@router.get("/readings")
def readings(
    point: str = Query(..., description="监测点位"),
    sampled_at: str | None = Query(default=None, description="采样时刻"),
) -> dict[str, Any]:
    """同一采样时刻的所有材料（离线表 / 人工复测）与凭据。"""
    return supplement.readings_for_point(point, sampled_at)


@router.post("/late-reading")
def late_reading(payload: dict[str, Any]) -> dict[str, Any]:
    """核销途中或核销后送达的读数：核对有效受理与原待测项目。"""
    return supplement.register_late_reading(payload)


# ---- 巡检核销 ----

@router.post("/inspect-logs/{log_id}/close")
def close_log(log_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """巡检记录用点位补测核销凭据关闭预留待测项。"""
    return supplement.close_inspect_with_voucher(
        log_id,
        str(payload.get("voucher_no") or payload.get("凭据编号") or "").strip(),
        str(payload.get("operator") or payload.get("办理人") or "值班员").strip(),
    )


@router.get("/inspect-logs/{log_id}/review")
def log_review(log_id: int) -> dict[str, Any]:
    """巡检记录的复查资格、冲突读数与原待测项目。"""
    return supplement.review_eligibility(log_id)


# ---- 复查 ----

@router.get("/reviews")
def reviews() -> dict[str, Any]:
    return supplement.list_reviews()


@router.post("/reviews/{case_id}/close")
def close_case(case_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """办结复查：在两份冲突读数中指定一份作为最终结论。"""
    adopted = payload.get("adopted_reading_id")
    return supplement.close_review(
        case_id,
        adopted_reading_id=int(adopted) if adopted not in (None, "") else None,
        conclusion=str(payload.get("conclusion") or payload.get("remark") or "").strip(),
        operator=str(payload.get("operator") or "复查员").strip(),
    )


# ---- 隐患整改下达 ----

@router.post("/hazards/{hazard_id}/issue")
def issue_hazard(hazard_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """班组从对应位置实际下达整改待办。"""
    return supplement.issue_hazard_from_location(
        hazard_id,
        str(payload.get("team") or payload.get("班组") or "").strip(),
        str(payload.get("operator") or payload.get("下达人") or "班组").strip(),
    )
