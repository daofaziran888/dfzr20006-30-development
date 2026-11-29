"""离线补测表导入、点位补测核销凭据与冲突复查。

值班员把巡检员断线期间抄录的离线补测表导入瓦斯监测，逐行核对
点位、采样时刻、单位和填报来源；每份通过归属核对的补测读数出具一张
点位补测核销凭据，供巡检记录办理核销。同一采样时刻出现不同读数时，
两份读数都保留可查，并给冲突读数登记复查办理资格。

内部辅助表以下划线开头，不计入 18 个业务模块。
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import date, datetime, timedelta
from typing import Any

from app.store import store

BATCH_TABLE = "_supplement_batch"
ROW_TABLE = "_supplement_row"
VOUCHER_TABLE = "_supplement_voucher"
REVIEW_TABLE = "_supplement_review"

GAS_ALERT_THRESHOLD = 1.0
GAS_EMERGENCY_THRESHOLD = 1.5

# 可溯源的现场读数来源；离线表、现场监测、人工复测都可作为核销依据。
VALID_SOURCES = ("离线补测表", "现场监测", "人工复测")
DEFAULT_IMPORT_SOURCE = "离线补测表"

PENDING_CLEARED = "待核销"
PENDING_CLOSED = "已核销"

# 内存仓库没有事务，用进程内锁保证“一份结论关闭待测项”的检查与写入原子。
_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _next_id(table: str) -> int:
    rows = store.rows(table)
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _append(table: str, row: dict[str, Any]) -> dict[str, Any]:
    row.setdefault("id", _next_id(table))
    store.rows(table).append(row)
    return row


def normalize_time(value: Any) -> str | None:
    """把采样时刻统一成 YYYY-MM-DDTHH:MM:SS，便于跨材料比对。"""
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("/", "-").replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1]
    candidates = [text]
    if text.count(":") == 1:
        candidates.append(text + ":00")
    for candidate in candidates:
        try:
            return datetime.fromisoformat(candidate).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    return None


def normalize_unit(value: Any) -> str:
    text = str(value or "").strip()
    if text in ("%", "％", "百分比", "percent"):
        return "%"
    return text


def parse_value(value: Any) -> float | None:
    text = str(value or "").strip().replace("％", "").replace("%", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def format_value(value: float) -> str:
    return f"{value:g}"


def reading_value(row: dict[str, Any]) -> float | None:
    return parse_value(row.get("瓦斯浓度"))


def conclusion_for(value: float) -> str:
    if value >= GAS_EMERGENCY_THRESHOLD:
        return "紧急超限"
    if value >= GAS_ALERT_THRESHOLD:
        return "超限"
    return "合格"


def _fingerprint(rows: list[dict[str, Any]]) -> str:
    """整表内容指纹：同一张表重传时用于识别，避免重复读数。"""
    canonical = [
        [
            str(row.get("点位") or row.get("监测位置") or "").strip(),
            normalize_time(row.get("采样时刻") or row.get("监测时刻")) or "",
            format_value(parse_value(row.get("读数") if "读数" in row else row.get("瓦斯浓度")) or 0.0),
            normalize_unit(row.get("单位")),
            str(row.get("填报来源") or DEFAULT_IMPORT_SOURCE).strip(),
        ]
        for row in rows
        if isinstance(row, dict)
    ]
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _batch_by_sheet(sheet_no: str) -> dict[str, Any] | None:
    if not sheet_no:
        return None
    for batch in store.rows(BATCH_TABLE):
        if batch.get("离线表编号") == sheet_no:
            return batch
    return None


def _batch_by_fingerprint(fingerprint: str) -> dict[str, Any] | None:
    for batch in store.rows(BATCH_TABLE):
        if batch.get("表指纹") == fingerprint:
            return batch
    return None


# ---------------------------------------------------------------------------
# 归属核对
# ---------------------------------------------------------------------------

def _logs_with_pending() -> list[dict[str, Any]]:
    return [row for row in store.rows("inspect_log") if row.get("待测项目")]


def _log_by_point_time(point: str, sampled_at: str) -> dict[str, Any] | None:
    for row in _logs_with_pending():
        if row.get("检查点位") != point:
            continue
        if normalize_time(row.get("待测采样时刻")) == sampled_at:
            return row
    return None


def _match_log(
    *,
    point: str,
    sampled_at: str,
    unit: str,
    inspect_log_id: int | None,
) -> tuple[dict[str, Any] | None, str]:
    """找出该行应当归属的巡检待测项（含已核销项，迟到材料仍可归属）。"""
    candidates = _logs_with_pending()
    if inspect_log_id is not None:
        candidates = [row for row in candidates if int(row.get("id", 0)) == inspect_log_id]
    for row in candidates:
        if row.get("检查点位") != point:
            continue
        if normalize_time(row.get("待测采样时刻")) != sampled_at:
            continue
        if unit != "%":
            return None, f"单位与待测项目「{row.get('待测项目')}」不符，应为 %"
        return row, ""
    if inspect_log_id is not None:
        log = store.find("inspect_log", inspect_log_id)
        if log is None:
            return None, f"巡检记录 {inspect_log_id} 不存在"
        if not log.get("待测项目"):
            return None, "指定巡检记录没有预留待测项目"
        return None, "点位或采样时刻与指定巡检记录的待测项不一致"
    return None, "没有找到点位与采样时刻都一致的待测巡检项"


def _readings_at(point: str, sampled_at: str) -> list[dict[str, Any]]:
    return [
        row for row in store.rows("gas_monitor")
        if row.get("监测位置") == point
        and normalize_time(row.get("监测时刻")) == sampled_at
    ]


def _find_conflicts(
    point: str,
    sampled_at: str,
    value: float,
    exclude_id: int | None = None,
) -> list[dict[str, Any]]:
    conflicts = []
    for row in _readings_at(point, sampled_at):
        if exclude_id is not None and int(row.get("id", 0)) == exclude_id:
            continue
        other = reading_value(row)
        if other is not None and abs(other - value) > 1e-9:
            conflicts.append(row)
    return conflicts


# ---------------------------------------------------------------------------
# 凭据与复查案件
# ---------------------------------------------------------------------------

def _voucher_by_no(voucher_no: str) -> dict[str, Any] | None:
    text = str(voucher_no or "").strip()
    if not text:
        return None
    for row in store.rows(VOUCHER_TABLE):
        if row.get("凭据编号") == text:
            return row
    return None


def _voucher_for_reading(reading_id: int) -> dict[str, Any] | None:
    for row in store.rows(VOUCHER_TABLE):
        if int(row.get("读数id") or 0) == int(reading_id):
            return row
    return None


def _next_batch_no() -> str:
    seq = len(store.rows(BATCH_TABLE)) + 1
    return f"SUPB-{date.today():%Y%m%d}-{seq:03d}"


def _ensure_voucher(
    *,
    reading: dict[str, Any],
    batch_no: str,
    row_no: int,
    conflicts: list[dict[str, Any]],
    operator: str,
    log_id: int | None,
    batch_id: int | None = None,
    row_id: int | None = None,
) -> dict[str, Any]:
    existing = _voucher_for_reading(int(reading["id"]))
    if existing is not None:
        if conflicts:
            existing["复查办理资格"] = True
        return existing
    value = reading_value(reading) or 0.0
    voucher = _append(VOUCHER_TABLE, {
        "凭据编号": f"SUPV-{batch_no}-{row_no:02d}",
        "batch_id": batch_id,
        "row_id": row_id,
        "读数id": int(reading["id"]),
        "巡检记录id": log_id,
        "点位": reading.get("监测位置"),
        "采样时刻": normalize_time(reading.get("监测时刻")),
        "读数": format_value(value),
        "单位": normalize_unit(reading.get("单位")),
        "填报来源": reading.get("填报来源", DEFAULT_IMPORT_SOURCE),
        "结论": conclusion_for(value),
        "状态": "有效",
        "出具时刻": _now(),
        "出具人": operator,
        "冲突读数id": [int(row["id"]) for row in conflicts],
        "复查办理资格": bool(conflicts),
        "复查案件编号": None,
        "核销时刻": None,
        "核销巡检记录": None,
        "核销人": None,
    })
    reading["凭据编号"] = voucher["凭据编号"]
    return voucher


def _review_cases_for_log(log_id: int) -> list[dict[str, Any]]:
    return [
        row for row in store.rows(REVIEW_TABLE)
        if int(row.get("巡检记录id") or 0) == int(log_id)
    ]


def _open_review_for_log(
    log_id: int,
    point: str,
    sampled_at: str,
) -> dict[str, Any] | None:
    for row in _review_cases_for_log(log_id):
        if row.get("状态") != "待复查":
            continue
        if row.get("点位") == point and row.get("采样时刻") == sampled_at:
            return row
    return None


def _ensure_review(
    *,
    log: dict[str, Any],
    point: str,
    sampled_at: str,
    readings: list[dict[str, Any]],
    reason: str,
) -> dict[str, Any]:
    case = _open_review_for_log(int(log["id"]), point, sampled_at)
    reading_ids = sorted({int(row["id"]) for row in readings})
    if case is None:
        seq = len(store.rows(REVIEW_TABLE)) + 1
        case = _append(REVIEW_TABLE, {
            "案件编号": f"SUPR-{date.today():%Y%m%d}-{seq:03d}",
            "巡检记录id": int(log["id"]),
            "点位": point,
            "采样时刻": sampled_at,
            "待测项目": log.get("待测项目"),
            "读数id": reading_ids,
            "冲突说明": reason,
            "状态": "待复查",
            "复查办理资格": True,
            "资格说明": "同一采样时刻存在两份不同读数，可凭复查办理资格办结",
            "核销凭据编号": None,
            "采用读数id": None,
            "复查结论": "",
            "办理人": "",
            "办结时刻": None,
        })
    else:
        case["读数id"] = sorted(set(case.get("读数id", [])) | set(reading_ids))
    # 冲突读数对应的凭据都标记复查办理资格。
    for reading in readings:
        voucher = _voucher_for_reading(int(reading["id"]))
        if voucher is not None:
            voucher["复查办理资格"] = True
            voucher["复查案件编号"] = case["案件编号"]
    return case


def _review_summary(case: dict[str, Any] | None) -> dict[str, Any]:
    if case is None:
        return {
            "资格": False,
            "可继续办理": False,
            "状态": "无复查案件",
            "说明": "没有同一采样时刻的冲突读数",
        }
    open_case = case.get("状态") == "待复查"
    return {
        "资格": bool(case.get("复查办理资格")) and open_case,
        "可继续办理": bool(case.get("复查办理资格")) and open_case,
        "案件编号": case.get("案件编号"),
        "状态": case.get("状态"),
        "说明": (
            "冲突读数已登记复查办理资格，可继续办结复查"
            if open_case else "复查案件已办结，不能再次办理"
        ),
    }


# ---------------------------------------------------------------------------
# 读数落账
# ---------------------------------------------------------------------------

def _ingest_reading(
    *,
    point: str,
    sampled_at: str,
    value: float,
    unit: str,
    source: str,
    log: dict[str, Any],
    batch_no: str,
    row_no: int,
    operator: str,
) -> tuple[dict[str, Any], bool]:
    """把一份现场读数落入瓦斯监测；相同来源、相同读数的重传直接复用。"""
    for existing in _readings_at(point, sampled_at):
        if existing.get("填报来源") != source:
            continue
        if reading_value(existing) == value:
            return existing, True

    level = conclusion_for(value)
    reading = _append("gas_monitor", {
        "status": "已确认",
        "pending": False,
        "abnormal": level != "合格",
        "监测位置": point,
        "瓦斯浓度": f"{format_value(value)}%",
        "单位": unit,
        "一氧化碳": "",
        "监测时刻": sampled_at,
        "填报来源": source,
        "采样来源": source,
        "补测批次编号": batch_no,
        "补测行号": row_no,
        "登记编号": f"GAS-{batch_no}-{row_no:02d}",
        "巡检记录id": int(log["id"]),
        "负责人": operator,
        "生效版本": "v1.0",
        "备注说明": f"{source}读数，归巡检记录 {log['id']} 的待测项",
    })
    return reading, False


def _attach_existing_vouchers(
    reading: dict[str, Any],
    conflicts: list[dict[str, Any]],
    operator: str,
    log_id: int,
) -> None:
    """既有材料（例如人工复测）也补一张凭据，便于两份读数二选一核销。"""
    for other in conflicts:
        if _voucher_for_reading(int(other["id"])) is not None:
            continue
        if other.get("填报来源") not in VALID_SOURCES:
            continue
        _ensure_voucher(
            reading=other,
            batch_no=f"EXIST-{int(other['id']):04d}",
            row_no=int(other["id"]),
            conflicts=[reading],
            operator=operator,
            log_id=log_id,
        )


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------

def _process_row(
    *,
    batch: dict[str, Any],
    row: dict[str, Any],
    raw: dict[str, Any],
    operator: str,
) -> dict[str, Any]:
    """校验一行并归属到原待测项；失败时保留该行供补正。"""
    point = str(raw.get("点位") or raw.get("监测位置") or "").strip()
    sampled_at = normalize_time(raw.get("采样时刻") or raw.get("监测时刻"))
    value = parse_value(raw.get("读数") if "读数" in raw else raw.get("瓦斯浓度"))
    unit = normalize_unit(raw.get("单位"))
    source = str(raw.get("填报来源") or DEFAULT_IMPORT_SOURCE).strip()
    raw_log_id = raw.get("巡检记录id")
    if raw_log_id in ("", None):
        inspect_log_id = None
    else:
        try:
            inspect_log_id = int(raw_log_id)
        except (TypeError, ValueError):
            inspect_log_id = None

    row.update({
        "点位": point,
        "采样时刻": sampled_at,
        "读数": format_value(value) if value is not None else str(raw.get("读数") or ""),
        "单位": unit,
        "填报来源": source,
        "巡检记录id": inspect_log_id,
        "归属状态": "未通过归属核对",
        "归属说明": "",
        "reading_id": None,
        "voucher_id": None,
        "重复": False,
        "冲突": False,
    })

    def reject(reason: str) -> dict[str, Any]:
        row["归属说明"] = reason
        return {"ok": False, "row": row}

    if not point:
        return reject("缺少点位")
    if sampled_at is None:
        return reject("采样时刻格式无效")
    if value is None:
        return reject("读数必须是数值")
    if not unit:
        return reject("缺少单位")
    if unit != "%":
        return reject("瓦斯浓度单位应为 %")
    if source not in VALID_SOURCES:
        return reject(f"填报来源「{source}」不在可受理范围内")

    log, reason = _match_log(
        point=point,
        sampled_at=sampled_at,
        unit=unit,
        inspect_log_id=inspect_log_id,
    )
    if log is None:
        return reject(reason)
    row["巡检记录id"] = int(log["id"])

    reading, duplicated = _ingest_reading(
        point=point,
        sampled_at=sampled_at,
        value=value,
        unit=unit,
        source=source,
        log=log,
        batch_no=batch["批次编号"],
        row_no=int(row["行号"]),
        operator=operator,
    )
    row["reading_id"] = int(reading["id"])
    row["重复"] = duplicated

    conflicts = _find_conflicts(point, sampled_at, value, exclude_id=int(reading["id"]))
    _attach_existing_vouchers(reading, conflicts, operator, int(log["id"]))

    voucher = _ensure_voucher(
        reading=reading,
        batch_no=batch["批次编号"],
        row_no=int(row["行号"]),
        conflicts=conflicts,
        operator=operator,
        log_id=int(log["id"]),
        batch_id=batch.get("id"),
        row_id=row.get("id"),
    )
    voucher["row_id"] = row.get("id")
    voucher["巡检记录id"] = int(log["id"])
    row["voucher_id"] = int(voucher["id"])
    row["归属状态"] = "已归属"
    row["归属说明"] = f"归属巡检记录 {log['id']} 的待测项「{log.get('待测项目')}」"
    row["冲突"] = bool(conflicts)

    case = None
    if conflicts:
        case = _ensure_review(
            log=log,
            point=point,
            sampled_at=sampled_at,
            readings=[reading, *conflicts],
            reason="同一采样时刻存在不同读数：" + "、".join(
                f"{format_value(reading_value(item) or 0)}%"
                for item in [reading, *conflicts]
            ),
        )
        reading["复查案件编号"] = case.get("案件编号")

    return {
        "ok": True,
        "row": row,
        "reading": reading,
        "voucher": voucher,
        "case": case,
        "duplicated": duplicated,
    }


def _refresh_batch(batch: dict[str, Any]) -> None:
    rows = _batch_rows(batch)
    accepted = [row for row in rows if row.get("归属状态") in ("已归属", "已补正重入")]
    rejected = [row for row in rows if row.get("归属状态") == "未通过归属核对"]
    batch["接收行数"] = len(accepted)
    batch["待补正行数"] = len(rejected)
    if not rows or not rejected:
        batch["status"] = "已受理"
    elif not accepted:
        batch["status"] = "待补正"
    else:
        batch["status"] = "部分补正"
    batch["读数id"] = sorted({
        int(row["reading_id"]) for row in accepted if row.get("reading_id")
    })
    batch["凭据编号"] = sorted({
        voucher["凭据编号"]
        for voucher in (
            _voucher_by_no_id(int(row["voucher_id"]))
            for row in accepted if row.get("voucher_id")
        )
        if voucher is not None
    })


def _voucher_by_no_id(voucher_id: int) -> dict[str, Any] | None:
    for row in store.rows(VOUCHER_TABLE):
        if int(row.get("id", 0)) == int(voucher_id):
            return row
    return None


def _import_digest(batch: dict[str, Any]) -> dict[str, Any]:
    rows = _batch_rows(batch)
    vouchers = _batch_vouchers(batch)
    cases = _batch_cases(batch)
    return {
        "ok": True,
        "message": (
            f"离线表 {batch['批次编号']}：接收 {batch['接收行数']} 行，"
            f"待补正 {batch['待补正行数']} 行，凭据 {len(vouchers)} 张"
        ),
        "batch": batch,
        "entry": batch,
        "rows": rows,
        "readings": _batch_readings(batch),
        "vouchers": vouchers,
        "conflicts": cases,
        "rejected_rows": [
            row for row in rows if row.get("归属状态") == "未通过归属核对"
        ],
        "复查": _review_summary(cases[0] if cases else None),
    }


def import_offline_table(payload: dict[str, Any]) -> dict[str, Any]:
    """导入一张离线补测表；同一张表重传直接返回原批次，不产生重复读数。"""
    with _LOCK:
        sheet_no = str(payload.get("离线表编号") or "").strip()
        operator = str(payload.get("导入人") or "值班员").strip()
        raw_rows = payload.get("行") or payload.get("表") or []
        if not isinstance(raw_rows, list) or not raw_rows:
            return {"ok": False, "message": "离线补测表没有可导入的数据行", "entry": None}
        if any(not isinstance(raw, dict) for raw in raw_rows):
            return {"ok": False, "message": "离线补测表数据行格式无效", "entry": None}

        fingerprint = _fingerprint(raw_rows)
        existing = _batch_by_sheet(sheet_no) or _batch_by_fingerprint(fingerprint)
        if existing is not None:
            digest = _import_digest(existing)
            digest["duplicated"] = True
            digest["message"] = (
                f"离线表 {existing.get('批次编号')} 已受理，本次重传未产生新读数；"
                f"接收 {existing.get('接收行数')} 行，待补正 {existing.get('待补正行数')} 行"
            )
            return digest

        batch = _append(BATCH_TABLE, {
            "批次编号": _next_batch_no(),
            "离线表编号": sheet_no or f"FP-{fingerprint[:12]}",
            "表指纹": fingerprint,
            "导入人": operator,
            "导入时刻": _now(),
            "行数": len(raw_rows),
            "接收行数": 0,
            "待补正行数": 0,
            "读数id": [],
            "凭据编号": [],
            "status": "已受理",
            "duplicated": False,
        })

        for index, raw in enumerate(raw_rows, start=1):
            row = _append(ROW_TABLE, {
                "batch_id": int(batch["id"]),
                "行号": index,
                "补正次数": 0,
                "创建时刻": _now(),
            })
            _process_row(batch=batch, row=row, raw=raw, operator=operator)

        _refresh_batch(batch)
        digest = _import_digest(batch)
        digest["duplicated"] = False
        return digest


def correct_rejected_row(row_id: int, values: dict[str, Any]) -> dict[str, Any]:
    """未通过归属核对的行补正后单独重入，不必重传整张离线表。"""
    with _LOCK:
        row = store.find(ROW_TABLE, row_id)
        if row is None:
            return {"ok": False, "message": f"补测行 {row_id} 不存在"}
        if row.get("归属状态") in ("已归属", "已补正重入"):
            return {"ok": False, "message": "该行已归属成功，无需补正"}
        batch = store.find(BATCH_TABLE, int(row.get("batch_id") or 0))
        if batch is None:
            return {"ok": False, "message": "补测行所属批次不存在"}

        merged = {
            "点位": values.get("点位") or row.get("点位"),
            "采样时刻": values.get("采样时刻") or row.get("采样时刻"),
            "读数": values.get("读数") if values.get("读数") not in (None, "") else row.get("读数"),
            "单位": values.get("单位") or row.get("单位"),
            "填报来源": values.get("填报来源") or row.get("填报来源"),
            "巡检记录id": values.get("巡检记录id", row.get("巡检记录id")),
        }
        row["补正次数"] = int(row.get("补正次数") or 0) + 1
        result = _process_row(
            batch=batch,
            row=row,
            raw=merged,
            operator=str(batch.get("导入人") or "值班员"),
        )
        if result["ok"]:
            row["归属状态"] = "已补正重入"
        _refresh_batch(batch)
        cases = _batch_cases(batch)
        return {
            "ok": result["ok"],
            "message": (
                f"补测行已补正重入，归属巡检记录 {row.get('巡检记录id')}"
                if result["ok"] else row.get("归属说明", "补正失败")
            ),
            "entry": row,
            "row": row,
            "reading": result.get("reading"),
            "voucher": result.get("voucher"),
            "复查": _review_summary(cases[0] if cases else None),
        }


# ---------------------------------------------------------------------------
# 迟到读数
# ---------------------------------------------------------------------------

def register_late_reading(payload: dict[str, Any]) -> dict[str, Any]:
    """核销途中或核销后送达的读数：核对有效受理与原待测项目。"""
    with _LOCK:
        point = str(payload.get("点位") or payload.get("监测位置") or "").strip()
        sampled_at = normalize_time(payload.get("采样时刻") or payload.get("监测时刻"))
        value = parse_value(payload.get("读数") if "读数" in payload else payload.get("瓦斯浓度"))
        unit = normalize_unit(payload.get("单位"))
        source = str(payload.get("填报来源") or "现场监测").strip()
        operator = str(payload.get("送达人") or "巡检员").strip()

        if not point or sampled_at is None or value is None:
            return {"ok": False, "message": "迟到读数缺少点位、采样时刻或有效读数"}
        if unit != "%":
            return {"ok": False, "message": "瓦斯浓度单位应为 %"}
        if source not in VALID_SOURCES:
            return {"ok": False, "message": f"填报来源「{source}」不在可受理范围内"}

        log = _log_by_point_time(point, sampled_at)
        if log is None:
            return {
                "ok": False,
                "有效受理": False,
                "message": "迟到读数与任何原待测项目都不匹配，不能受理",
            }

        case = _open_review_for_log(int(log["id"]), point, sampled_at)
        original_voucher = _voucher_by_no(str(log.get("核销凭据编号") or ""))
        accepted_before = (
            original_voucher is not None
            and original_voucher.get("状态") in ("有效", "已核销")
        )
        pending_open = log.get("待测状态") == PENDING_CLEARED

        # 相同内容已经入账则按重复送达处理，不新增读数。
        for existing in _readings_at(point, sampled_at):
            if existing.get("填报来源") == source and reading_value(existing) == value:
                return {
                    "ok": True,
                    "duplicated": True,
                    "accepted": True,
                    "有效受理": accepted_before,
                    "message": "该读数此前已受理，本次未重复入账",
                    "reading": existing,
                    "原待测项目": _project_view(log),
                    "待测状态": log.get("待测状态"),
                    "可关闭待测项": pending_open,
                    "复查": _review_summary(case),
                }

        conflicts = _find_conflicts(point, sampled_at, value)
        # 原核销凭据已采纳的读数与迟到读数一致，则同值材料只是补证，不构成冲突；
        # 同一采样时刻其他不同读数仍保留为冲突。
        adopted_id = original_voucher.get("读数id") if original_voucher else None
        if adopted_id is not None:
            adopted = store.find("gas_monitor", int(adopted_id))
            if adopted is not None and reading_value(adopted) == value:
                conflicts = [
                    row for row in conflicts if reading_value(row) != value
                ]
        batch_no = f"LATE-{date.today():%Y%m%d}"
        reading, duplicated = _ingest_reading(
            point=point,
            sampled_at=sampled_at,
            value=value,
            unit=unit,
            source=source,
            log=log,
            batch_no=batch_no,
            row_no=_next_id("gas_monitor"),
            operator=operator,
        )
        _attach_existing_vouchers(reading, conflicts, operator, int(log["id"]))
        voucher = _ensure_voucher(
            reading=reading,
            batch_no=batch_no,
            row_no=int(reading["id"]),
            conflicts=conflicts,
            operator=operator,
            log_id=int(log["id"]),
        )

        if pending_open:
            # 核销前到达：仍可作为一份有效读数参与核销，但不能重复关闭。
            if conflicts:
                case = _ensure_review(
                    log=log,
                    point=point,
                    sampled_at=sampled_at,
                    readings=[reading, *conflicts],
                    reason="核销前收到迟到读数，同一采样时刻读数不一致",
                )
                reading["复查案件编号"] = case.get("案件编号")
            return {
                "ok": True,
                "duplicated": duplicated,
                "accepted": True,
                "message": "迟到读数已受理，待测项尚未核销，可由其中一份有效结论关闭",
                "reading": reading,
                "voucher": voucher,
                "有效受理": True,
                "原待测项目": _project_view(log),
                "待测状态": log.get("待测状态"),
                "可关闭待测项": True,
                "复查": _review_summary(case),
            }

        # 待测项已经核销：迟到读数不能重新关闭，只能进入复查办理。
        if conflicts:
            case = _ensure_review(
                log=log,
                point=point,
                sampled_at=sampled_at,
                readings=[reading, *conflicts],
                reason="核销后送达的迟到读数，与原核销结论不一致",
            )
            reading["复查案件编号"] = case.get("案件编号")
            message = (
                f"原待测项已由凭据 {log.get('核销凭据编号') or '—'} 核销，"
                "迟到读数不能重新关闭；已登记复查办理资格"
            )
        else:
            message = "原待测项已核销，迟到读数与已核销结论一致，仅作补证留存"

        return {
            "ok": True,
            "duplicated": duplicated,
            "accepted": True,
            "message": message,
            "reading": reading,
            "voucher": voucher,
            "有效受理": accepted_before,
            "原待测项目": _project_view(log),
            "待测状态": log.get("待测状态"),
            "可关闭待测项": False,
            "原核销凭据": original_voucher,
            "复查": _review_summary(case),
        }


def _project_view(log: dict[str, Any]) -> dict[str, Any]:
    return {
        "巡检记录id": log.get("id"),
        "检查点位": log.get("检查点位"),
        "待测项目": log.get("待测项目"),
        "待测采样时刻": normalize_time(log.get("待测采样时刻")),
        "待测状态": log.get("待测状态"),
        "核销凭据编号": log.get("核销凭据编号"),
    }


# ---------------------------------------------------------------------------
# 核销
# ---------------------------------------------------------------------------

def close_inspect_with_voucher(
    log_id: int,
    voucher_no: str,
    operator: str = "值班员",
) -> dict[str, Any]:
    """巡检记录用点位补测核销凭据核销预留待测项。

    同一待测项只允许一份有效凭据关闭；并发提交的第二份会被拒绝，
    冲突读数转为复查办理。
    """
    with _LOCK:
        log = store.find("inspect_log", log_id)
        if log is None:
            return {"ok": False, "message": f"巡检记录 {log_id} 不存在", "entry": None}
        if not log.get("待测项目"):
            return {"ok": False, "message": "该巡检记录没有预留待测项目", "entry": log}
        if not str(voucher_no or "").strip():
            return {"ok": False, "message": "核销需要提供点位补测核销凭据编号", "entry": log}
        voucher = _voucher_by_no(voucher_no)
        if voucher is None:
            return {"ok": False, "message": f"核销凭据 {voucher_no} 不存在", "entry": log}
        if voucher.get("状态") == "已核销":
            return {
                "ok": False,
                "message": f"凭据 {voucher_no} 已用于核销，不能重复办理",
                "existing_voucher": voucher,
                "entry": log,
            }
        if voucher.get("状态") != "有效":
            return {"ok": False, "message": f"凭据 {voucher_no} 当前不可用", "entry": log}
        if log.get("待测状态") == PENDING_CLOSED:
            closed_voucher = _voucher_by_no(str(log.get("核销凭据编号") or ""))
            return {
                "ok": False,
                "message": (
                    f"待测项已由凭据 {log.get('核销凭据编号')} 核销，"
                    "同一待测项只能由一份有效结论关闭"
                ),
                "closed_voucher": closed_voucher,
                "entry": log,
                "复查": _review_summary(_open_review_for_log(
                    int(log_id),
                    str(log.get("检查点位") or ""),
                    normalize_time(log.get("待测采样时刻")) or "",
                )),
            }
        if voucher.get("巡检记录id") not in (None, int(log_id)):
            return {
                "ok": False,
                "message": "凭据归属的巡检记录与原待测项目不一致，不能核销",
                "entry": log,
            }
        if voucher.get("点位") != log.get("检查点位") \
                or normalize_time(voucher.get("采样时刻")) != normalize_time(log.get("待测采样时刻")):
            return {
                "ok": False,
                "message": "凭据的点位或采样时刻与原待测项目不一致，不能核销",
                "entry": log,
            }

        value = parse_value(voucher.get("读数"))
        if value is None:
            return {"ok": False, "message": "凭据读数无效，不能核销", "entry": log}
        level = conclusion_for(value)
        closed_at = _now()
        log["检查结论"] = f"{level}（{format_value(value)}%）"
        log["检查结果"] = f"{format_value(value)}%"
        log["待测状态"] = PENDING_CLOSED
        log["核销凭据编号"] = voucher["凭据编号"]
        log["核销时刻"] = closed_at
        log["核销人"] = operator
        log["status"] = "已确认"
        log["pending"] = False
        log["abnormal"] = level != "合格"
        log["备注说明"] = (
            f"待测项已用点位补测核销凭据 {voucher['凭据编号']} 核销，结论 {level}"
        )

        voucher["状态"] = "已核销"
        voucher["核销时刻"] = closed_at
        voucher["核销巡检记录"] = int(log_id)
        voucher["核销人"] = operator

        hazard = None
        if level != "合格":
            hazard = _sync_hazard(log, voucher, level, value)

        case = _open_review_for_log(
            int(log_id),
            str(log.get("检查点位") or ""),
            normalize_time(log.get("待测采样时刻")) or "",
        )
        if case is not None:
            case["核销凭据编号"] = voucher["凭据编号"]

        return {
            "ok": True,
            "message": f"巡检记录 {log_id} 已用凭据 {voucher['凭据编号']} 核销，结论 {level}",
            "entry": log,
            "log": log,
            "voucher": voucher,
            "hazard": hazard,
            "复查": _review_summary(case),
        }


def _plan_team(log: dict[str, Any]) -> str:
    plan_id = log.get("inspect_plan_id")
    if plan_id is not None:
        plan = store.find("inspect_plan", int(plan_id))
        if plan is not None and plan.get("检查班组"):
            return str(plan["检查班组"])
    return "安监班组A"


def _sync_hazard(
    log: dict[str, Any],
    voucher: dict[str, Any],
    level: str,
    value: float,
) -> dict[str, Any]:
    """超限结论同步到隐患整改待办，并带上点位对应班组。"""
    for hazard in store.rows("hazard_rectify"):
        if hazard.get("来源凭据编号") == voucher["凭据编号"]:
            return hazard

    team = _plan_team(log)
    location = str(log.get("检查点位") or "")
    emergency = level == "紧急超限"
    hazard = _append("hazard_rectify", {
        "id": _next_id("hazard_rectify"),
        "status": "待确认",
        "pending": True,
        "abnormal": True,
        "隐患描述": (
            f"{location} 瓦斯浓度 {format_value(value)}% {level}，"
            f"凭据 {voucher['凭据编号']} 核销后转入整改"
        ),
        "风险等级": "高风险" if emergency else "中风险",
        "整改措施": (
            "立即停产撤人，加强通风并复测确认" if emergency
            else "加强该点位通风，按班次复测并记录"
        ),
        "整改期限": (date.today() + timedelta(days=3 if emergency else 7)).isoformat(),
        "登记编号": f"HAZA-{voucher['凭据编号']}",
        "mine_id": log.get("mine_id", 1),
        "下达班组": team,
        "下达位置": location,
        "来源凭据编号": voucher["凭据编号"],
        "来源巡检记录id": int(log["id"]),
        "负责人": log.get("负责人", "李安监"),
        "生效版本": "v1.0",
        "备注说明": (
            f"由补测核销凭据 {voucher['凭据编号']} 同步生成，"
            f"待{team}在{location}办理"
        ),
    })
    return hazard


def issue_hazard_from_location(
    hazard_id: int,
    team: str,
    operator: str = "班组",
) -> dict[str, Any]:
    """班组从对应位置实际下达整改待办。"""
    with _LOCK:
        hazard = store.find("hazard_rectify", hazard_id)
        if hazard is None:
            return {"ok": False, "message": f"隐患单 {hazard_id} 不存在", "entry": None}
        expected = str(hazard.get("下达班组") or "").strip()
        if not expected:
            return {
                "ok": False,
                "message": "该隐患单不是由点位补测核销同步生成，没有指定下达班组",
                "entry": hazard,
            }
        if str(team or "").strip() != expected:
            return {
                "ok": False,
                "message": f"下达班组应为 {expected}，当前提交为 {team or '—'}",
                "entry": hazard,
            }
        if hazard.get("status") == "已确认":
            return {
                "ok": False,
                "message": "该隐患已下达，不能重复下达",
                "entry": hazard,
            }
        hazard["status"] = "已确认"
        hazard["pending"] = False
        hazard["下达班组确认"] = expected
        hazard["下达位置确认"] = hazard.get("下达位置")
        hazard["下达时刻"] = _now()
        hazard["下达人"] = operator
        return {
            "ok": True,
            "message": f"{expected} 已从 {hazard.get('下达位置')} 下达整改",
            "entry": hazard,
        }


# ---------------------------------------------------------------------------
# 复查
# ---------------------------------------------------------------------------

def close_review(
    case_id: int,
    *,
    adopted_reading_id: int | None,
    conclusion: str,
    operator: str,
) -> dict[str, Any]:
    with _LOCK:
        case = store.find(REVIEW_TABLE, case_id)
        if case is None:
            return {"ok": False, "message": f"复查案件 {case_id} 不存在", "entry": None}
        if case.get("状态") != "待复查":
            return {"ok": False, "message": "复查案件已办结，不能重复办理", "entry": case}
        if not case.get("复查办理资格"):
            return {"ok": False, "message": "该案件没有复查办理资格", "entry": case}

        if adopted_reading_id is None:
            return {"ok": False, "message": "复查办结需要指定采用的读数", "entry": case}
        if int(adopted_reading_id) not in [int(item) for item in case.get("读数id", [])]:
            return {"ok": False, "message": "采用读数不在该复查案件的冲突读数内", "entry": case}
        reading = store.find("gas_monitor", int(adopted_reading_id))
        if reading is None:
            return {"ok": False, "message": "采用的读数不存在", "entry": case}

        case["状态"] = "已办结"
        case["采用读数id"] = int(reading["id"])
        case["复查结论"] = conclusion or f"采用 {reading.get('瓦斯浓度')} 作为最终读数"
        case["办理人"] = operator
        case["办结时刻"] = _now()

        log = store.find("inspect_log", int(case.get("巡检记录id") or 0))
        if log is not None:
            log["复查状态"] = "已办结"
            log["复查结论"] = case["复查结论"]
            log["复查采用读数id"] = int(reading["id"])
            value = reading_value(reading)
            if value is not None:
                log["复查最终结论"] = f"{conclusion_for(value)}（{format_value(value)}%）"
        return {
            "ok": True,
            "message": f"复查案件 {case['案件编号']} 已办结，采用读数 {reading['id']}",
            "entry": case,
            "case": case,
            "adopted_reading": reading,
            "log": log,
        }


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def _public_case(case: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in case.items() if not key.startswith("_")}


def _batch_rows(batch: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row for row in store.rows(ROW_TABLE)
        if int(row.get("batch_id") or 0) == int(batch.get("id") or 0)
    ]


def _batch_readings(batch: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for reading_id in batch.get("读数id", []):
        reading = store.find("gas_monitor", int(reading_id))
        if reading is not None:
            result.append(reading)
    return result


def _batch_vouchers(batch: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for voucher_no in batch.get("凭据编号", []):
        voucher = _voucher_by_no(voucher_no)
        if voucher is not None:
            result.append(voucher)
    return result


def _batch_cases(batch: dict[str, Any]) -> list[dict[str, Any]]:
    reading_ids = {int(item) for item in batch.get("读数id", [])}
    cases = []
    for case in store.rows(REVIEW_TABLE):
        if reading_ids & {int(item) for item in case.get("读数id", [])}:
            cases.append(_public_case(case))
    return cases


def readings_for_point(point: str, sampled_at: str | None = None) -> dict[str, Any]:
    """同一采样时刻的两份材料都可查：返回读数、凭据与冲突案件。"""
    sampled = normalize_time(sampled_at) if sampled_at else None
    rows = []
    for reading in store.rows("gas_monitor"):
        if reading.get("监测位置") != point:
            continue
        reading_time = normalize_time(reading.get("监测时刻"))
        if sampled and reading_time != sampled:
            continue
        rows.append({
            **reading,
            "采样时刻": reading_time,
            "凭据": _voucher_for_reading(int(reading["id"])),
        })
    cases = [
        _public_case(case) for case in store.rows(REVIEW_TABLE)
        if case.get("点位") == point and (sampled is None or case.get("采样时刻") == sampled)
    ]
    return {
        "点位": point,
        "采样时刻": sampled,
        "count": len(rows),
        "readings": rows,
        "冲突案件": cases,
    }


def list_batches() -> dict[str, Any]:
    batches = store.rows(BATCH_TABLE)
    items = []
    for batch in batches:
        _refresh_batch(batch)
        rows = _batch_rows(batch)
        cases = _batch_cases(batch)
        items.append({
            **batch,
            "行": rows,
            "待补正行": [
                row for row in rows if row.get("归属状态") == "未通过归属核对"
            ],
            "冲突案件": cases,
            "复查": _review_summary(cases[0] if cases else None),
        })
    return {"total": len(items), "items": items}


def list_vouchers() -> dict[str, Any]:
    rows = store.rows(VOUCHER_TABLE)
    return {"total": len(rows), "items": rows}


def list_reviews() -> dict[str, Any]:
    rows = store.rows(REVIEW_TABLE)
    return {
        "total": len(rows),
        "items": [
            {
                **_public_case(case),
                "读数": [
                    store.find("gas_monitor", int(reading_id))
                    for reading_id in case.get("读数id", [])
                    if store.find("gas_monitor", int(reading_id)) is not None
                ],
                "复查": _review_summary(case),
            }
            for case in rows
        ],
    }


def review_eligibility(log_id: int) -> dict[str, Any]:
    log = store.find("inspect_log", log_id)
    if log is None:
        return {"ok": False, "message": f"巡检记录 {log_id} 不存在"}
    point = str(log.get("检查点位") or "")
    sampled_at = normalize_time(log.get("待测采样时刻")) or ""
    cases = _review_cases_for_log(log_id)
    open_case = _open_review_for_log(log_id, point, sampled_at)
    return {
        "ok": True,
        "巡检记录id": log_id,
        "原待测项目": _project_view(log),
        "案件": [_public_case(case) for case in cases],
        "复查": _review_summary(open_case),
        "读数": readings_for_point(point, sampled_at)["readings"],
    }
