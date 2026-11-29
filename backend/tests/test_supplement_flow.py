"""离线补测表导入 → 点位补测核销 → 冲突复查 的端到端测试。

场景对应值班员的实际办理顺序：
1. 巡检员离线记录 1.15%，同一采样时刻已有一份人工复测 0.35%；
2. 巡检记录仍在核销原待测项，断线恢复后才收到离线表；
3. 导入逐行核对点位、采样时刻、单位和填报来源；
4. 冲突时两份读数都可查，并发核销只能由一份有效结论关闭；
5. 同一张表重传不产生重复读数，未通过归属核对的行可单独补正；
6. 超限结论同步隐患整改待办，由对应班组从点位实际下达；
7. 核销途中的迟到读数核对有效受理与原待测项目，重传原表后继续办复查。
"""
from __future__ import annotations

import importlib
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "backend"))

import app.seed as seed
from app.main import app
from app.store import store

client = TestClient(app)

POINT = "西山-3#掘进工作面"
SAMPLED = "2026-11-26T09:20:00"
PENDING_LOG_ID = 5


@pytest.fixture(autouse=True)
def reset_store():
    store._tables = {
        name: [dict(row) for row in rows]
        for name, rows in importlib.reload(seed).SEED_ROWS.items()
    }
    yield


def _sheet(rows, sheet_no="OFF-001"):
    return {"离线表编号": sheet_no, "导入人": "值班员", "行": rows}


def _offline_row(value="1.15", unit="%", source="离线补测表", point=POINT, sampled="2026-11-26 09:20"):
    return {"点位": point, "采样时刻": sampled, "读数": value, "单位": unit, "填报来源": source}


def _import(rows, sheet_no="OFF-001"):
    return client.post("/api/supplement/import", json=_sheet(rows, sheet_no)).json()


def test_import_creates_reading_and_voucher_with_conflict_kept():
    """导入 1.15% 后与同刻 0.35% 人工复测并存，两份凭据都可查。"""
    result = _import([_offline_row()])
    assert result["ok"] is True
    assert result["batch"]["接收行数"] == 1
    assert len(result["vouchers"]) == 1
    assert result["vouchers"][0]["填报来源"] == "离线补测表"
    assert result["vouchers"][0]["复查办理资格"] is True

    readings = client.get(
        "/api/supplement/readings", params={"point": POINT, "sampled_at": SAMPLED}
    ).json()
    values = sorted(item["瓦斯浓度"] for item in readings["readings"])
    assert values == ["0.35%", "1.15%"]
    sources = {item["填报来源"] for item in readings["readings"]}
    assert sources == {"离线补测表", "人工复测"}
    # 两张凭据分别对应两份材料
    assert all(item["凭据"] for item in readings["readings"])
    assert len(readings["冲突案件"]) == 1


def test_import_checks_point_time_unit_and_source():
    """点位、采样时刻、单位、填报来源逐项核对，未通过的行保留待补正。"""
    result = _import([
        _offline_row(),
        _offline_row(unit="ppm"),
        _offline_row(point="不存在点位"),
        _offline_row(sampled="2026-11-26 10:30"),
        _offline_row(source="微信群转抄"),
    ])
    assert result["batch"]["接收行数"] == 1
    assert result["batch"]["待补正行数"] == 4
    reasons = "；".join(row["归属说明"] for row in result["rejected_rows"])
    assert "单位" in reasons
    assert "没有找到点位" in reasons
    assert "填报来源" in reasons


def test_resend_same_sheet_does_not_duplicate_readings():
    """同一张离线表重传直接复用原批次，瓦斯监测不新增读数。"""
    first = _import([_offline_row()])
    before = len(store.rows("gas_monitor"))
    second = _import([_offline_row()])
    assert second["duplicated"] is True
    assert second["batch"]["批次编号"] == first["batch"]["批次编号"]
    assert len(store.rows("gas_monitor")) == before
    assert len(second["readings"]) == 1


def test_rejected_row_can_be_corrected_individually():
    """未通过归属核对的行补正后单独重入，不影响同表其他行。"""
    result = _import([_offline_row(), _offline_row(unit="ppm")], sheet_no="OFF-002")
    rejected_row = result["rejected_rows"][0]
    assert rejected_row["归属状态"] == "未通过归属核对"

    corrected = client.post(
        f"/api/supplement/rows/{rejected_row['id']}/correct",
        json={"values": {"单位": "%"}},
    ).json()
    assert corrected["ok"] is True
    assert corrected["entry"]["归属状态"] == "已补正重入"
    assert corrected["entry"]["巡检记录id"] == PENDING_LOG_ID

    batch = client.get("/api/supplement/batches").json()["items"][0]
    assert batch["待补正行数"] == 0
    assert batch["status"] == "已受理"
    # 已归属的行不能被再次补正
    again = client.post(
        f"/api/supplement/rows/{rejected_row['id']}/correct", json={"values": {}}
    ).json()
    assert again["ok"] is False


def test_two_vouchers_cannot_both_close_the_pending_item():
    """两份冲突读数并发提交核销，只有一份有效结论能关闭待测项。"""
    result = _import([_offline_row()])
    offline_voucher = result["vouchers"][0]["凭据编号"]
    manual_voucher = next(
        voucher["凭据编号"]
        for voucher in client.get("/api/supplement/vouchers").json()["items"]
        if voucher["填报来源"] == "人工复测"
    )

    first = client.post(
        f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/close",
        json={"voucher_no": offline_voucher},
    ).json()
    second = client.post(
        f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/close",
        json={"voucher_no": manual_voucher},
    ).json()
    assert first["ok"] is True
    assert second["ok"] is False
    assert "只能由一份有效结论关闭" in second["message"]
    log = store.find("inspect_log", PENDING_LOG_ID)
    assert log["待测状态"] == "已核销"
    assert log["核销凭据编号"] == offline_voucher


def test_concurrent_close_only_one_wins():
    """线程并发提交两份凭据，仍然只有一份成功。"""
    result = _import([_offline_row()])
    vouchers = [voucher["凭据编号"] for voucher in result["vouchers"]]
    assert len(vouchers) == 1
    manual = next(
        voucher["凭据编号"]
        for voucher in client.get("/api/supplement/vouchers").json()["items"]
        if voucher["填报来源"] == "人工复测"
    )
    outcomes: list[bool] = []
    lock = threading.Lock()

    def close(voucher_no: str) -> None:
        payload = client.post(
            f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/close",
            json={"voucher_no": voucher_no},
        ).json()
        with lock:
            outcomes.append(bool(payload["ok"]))

    threads = [
        threading.Thread(target=close, args=(voucher_no,))
        for voucher_no in (vouchers[0], manual)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count(True) == 1


def test_review_eligibility_given_on_conflict():
    """冲突读数保留两份可查，并给出复查办理资格。"""
    _import([_offline_row()])
    eligibility = client.get(
        f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/review"
    ).json()
    assert eligibility["复查"]["资格"] is True
    assert eligibility["复查"]["状态"] == "待复查"
    assert len(eligibility["读数"]) == 2
    case = eligibility["案件"][0]
    assert case["状态"] == "待复查"
    assert len(case["读数id"]) == 2


def test_over_limit_closes_with_voucher_and_syncs_hazard():
    """超限结论核销后同步隐患整改待办，班组从对应位置下达。"""
    result = _import([_offline_row()])
    voucher = result["vouchers"][0]["凭据编号"]
    closed = client.post(
        f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/close",
        json={"voucher_no": voucher},
    ).json()
    assert closed["ok"] is True
    assert "超限" in closed["log"]["检查结论"]
    hazard = closed["hazard"]
    assert hazard["下达班组"] == "安监班组B"
    assert hazard["下达位置"] == POINT

    wrong_team = client.post(
        f"/api/supplement/hazards/{hazard['id']}/issue", json={"team": "安监班组C"}
    ).json()
    assert wrong_team["ok"] is False
    right_team = client.post(
        f"/api/supplement/hazards/{hazard['id']}/issue", json={"team": "安监班组B"}
    ).json()
    assert right_team["ok"] is True
    assert right_team["entry"]["status"] == "已确认"


def test_late_reading_during_close_then_resend_and_review():
    """核销途中收到迟到冲突读数：核对有效受理与原待测项，重传原表后继续办复查。"""
    result = _import([_offline_row()])
    voucher = result["vouchers"][0]["凭据编号"]

    late = client.post("/api/supplement/late-reading", json={
        "点位": POINT, "采样时刻": SAMPLED, "读数": "1.30",
        "单位": "%", "填报来源": "现场监测", "送达人": "巡检员",
    }).json()
    assert late["ok"] is True
    assert late["有效受理"] is True
    assert late["可关闭待测项"] is True
    assert late["原待测项目"]["巡检记录id"] == PENDING_LOG_ID
    assert late["复查"]["资格"] is True

    # 重传原表：不新增读数，复查资格保持
    before = len(store.rows("gas_monitor"))
    resent = _import([_offline_row()])
    assert resent["duplicated"] is True
    assert len(store.rows("gas_monitor")) == before
    assert resent["复查"]["可继续办理"] is True

    # 用原凭据核销；迟到凭据不能再关闭
    assert client.post(
        f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/close",
        json={"voucher_no": voucher},
    ).json()["ok"] is True
    blocked = client.post(
        f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/close",
        json={"voucher_no": late["voucher"]["凭据编号"]},
    ).json()
    assert blocked["ok"] is False

    # 复查可办结，并回写巡检记录
    case = client.get("/api/supplement/reviews").json()["items"][0]
    adopted = next(
        reading for reading in case["读数"] if reading["瓦斯浓度"] == "1.3%"
    )
    closed = client.post(
        f"/api/supplement/reviews/{case['id']}/close",
        json={"adopted_reading_id": adopted["id"], "remark": "现场监测读数优先"},
    ).json()
    assert closed["ok"] is True
    log = store.find("inspect_log", PENDING_LOG_ID)
    assert log["复查最终结论"] == "超限（1.3%）"
    again = client.post(
        f"/api/supplement/reviews/{case['id']}/close",
        json={"adopted_reading_id": adopted["id"]},
    ).json()
    assert again["ok"] is False


def test_late_reading_after_close_cannot_close_again():
    """核销后送达的冲突读数不能再次关闭待测项，只登记复查办理资格。"""
    result = _import([_offline_row()])
    voucher = result["vouchers"][0]["凭据编号"]
    assert client.post(
        f"/api/supplement/inspect-logs/{PENDING_LOG_ID}/close",
        json={"voucher_no": voucher},
    ).json()["ok"] is True

    late = client.post("/api/supplement/late-reading", json={
        "点位": POINT, "采样时刻": SAMPLED, "读数": "1.40",
        "单位": "%", "填报来源": "现场监测",
    }).json()
    assert late["ok"] is True
    assert late["可关闭待测项"] is False
    assert late["原待测项目"]["待测状态"] == "已核销"
    assert late["复查"]["资格"] is True
    assert store.find("inspect_log", PENDING_LOG_ID)["待测状态"] == "已核销"


def test_late_reading_must_match_pending_item():
    """迟到读数核对不到原待测项目时不受理。"""
    response = client.post("/api/supplement/late-reading", json={
        "点位": "西山-9#不存在的点位", "采样时刻": SAMPLED,
        "读数": "1.1", "单位": "%",
    }).json()
    assert response["ok"] is False
    assert response["有效受理"] is False


def test_auxiliary_tables_do_not_change_module_count():
    """补测辅助表不进 18 个业务模块与概览统计。"""
    _import([_offline_row()])
    assert client.get("/api/health").json()["modules"] == 18
    assert len(client.get("/api/overview").json()["modules"]) == 18
    assert len(client.get("/api/cross/all-snapshots").json()) == 18
