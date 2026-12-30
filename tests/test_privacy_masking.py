"""VIP 保养提醒统一脱敏规范测试：仅手机号与 18 位身份证号脱敏，VIN/姓名/车牌/门店等不做脱敏（全合成数据）。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import openpyxl
import pytest

import bitable_sync
import dms_client
import feishu_client as fc
import health_watchdog as hw
import import_excel as ie
import match_and_notify as mn
import privacy_utils as pu
import tracking_bitable as tb
import web_console as wc

_RAW_PHONE_RE = re.compile(r"(?<![0-9A-Za-z])(?:\+?86[\s-]?)?1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}(?![0-9A-Za-z])")
_RAW_ID_RE = re.compile(r"(?<![0-9A-Za-z])[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])")

SYNTH_PHONE = "13812345678"
SYNTH_PHONE_2 = "13987654321"
SYNTH_ID = "42010119900101123X"
SYNTH_VIN = "SYNTHVIP000123456"


def test_vip_privacy_utils_masks_only_phone_and_id_card():
    assert pu.mask_phone(SYNTH_PHONE) == "138****5678"
    assert pu.mask_id_card(SYNTH_ID) == "420101********123X"
    txt = pu.mask_sensitive_text(f"VIP车主合成甲 {SYNTH_VIN} 手机 {SYNTH_PHONE} 身份证 {SYNTH_ID}")
    assert SYNTH_PHONE not in txt and SYNTH_ID not in txt
    assert "138****5678" in txt and "420101********123X" in txt
    assert SYNTH_VIN in txt and "VIP车主合成甲" in txt


def test_vip_pages_apis_bitable_cards_and_import_mask_phone_and_id_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vip_cache_path = tmp_path / "vip_cache.json"
    sent_tasks_path = tmp_path / "sent_tasks.json"
    dms_dir = tmp_path / "dms_hub"
    dms_dir.mkdir(parents=True, exist_ok=True)

    vip_cache_path.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-30 00:00:00",
                "count": 1,
                "by_vin": {
                    SYNTH_VIN: {
                        "vin": SYNTH_VIN,
                        "name": "合成黑金车主甲",
                        "vip_level": "黑金VIP",
                        "series": "全新M817",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (dms_dir / "maintenance_reminders.json").write_text(
        json.dumps(
            {
                "synced_at": "2026-12-30 08:30:00",
                "snapshot_date": "2026-12-30",
                "record_count": 1,
                "records": [
                    {
                        "task_code": "TK_PRIV_001",
                        "vin": SYNTH_VIN,
                        "store_code": "D001",
                        "store_name": "武汉光谷示范店",
                        "region": "华中区",
                        "task_type": f"首保邀约 备联{SYNTH_PHONE} 证件{SYNTH_ID}",
                        "driver_phone": SYNTH_PHONE,
                        "owner_phone": SYNTH_PHONE_2,
                        "due_at": "2026-12-31",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sent_tasks_path.write_text(json.dumps({"tasks": {}}, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(bitable_sync, "VIP_CACHE_PATH", vip_cache_path)
    monkeypatch.setattr(mn, "SENT_TASKS_PATH", sent_tasks_path)
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(dms_dir))
    monkeypatch.setattr(dms_client, "_CACHE", {"sig": None, "payload": None})
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    monkeypatch.setattr(
        wc,
        "get_hub_status",
        lambda: {
            "online": True,
            "ready": True,
            "synced_at": "2026-12-30 08:30:00",
            "snapshot_date": "2026-12-30",
            "record_count": 1,
        },
    )
    monkeypatch.setitem(wc._task_state, "last_error", f"拉取异常 {SYNTH_PHONE} / {SYNTH_ID}")
    monkeypatch.setitem(
        wc._task_state,
        "last_result",
        {
            "ok": True,
            "vin": SYNTH_VIN,
            "owner_name": "合成黑金车主甲",
            "owner_phone": SYNTH_PHONE,
            "note": f"证件 {SYNTH_ID}",
        },
    )

    client = wc.app.test_client()

    # 1) HTML 页面：/ 与 /contacts
    dash_html = client.get("/").get_data(as_text=True)
    dash_visible = dash_html.split("<body", 1)[1].split("<script", 1)[0]
    assert not _RAW_PHONE_RE.search(dash_visible)
    assert not _RAW_ID_RE.search(dash_visible)
    assert SYNTH_VIN in dash_visible
    assert "合成黑金车主甲" in dash_visible
    assert "138****5678" in dash_visible
    assert "420101********123X" in dash_visible
    assert "已脱敏" not in dash_visible and "页面均已脱敏" not in dash_visible

    contacts_html = client.get(f"/contacts?sync_ok=0&sync_msg=失败{SYNTH_PHONE}证件{SYNTH_ID}").get_data(as_text=True)
    contacts_visible = contacts_html.split("<body", 1)[1].split("<script", 1)[0]
    assert not _RAW_PHONE_RE.search(contacts_visible)
    assert not _RAW_ID_RE.search(contacts_visible)
    assert "138****5678" in contacts_visible
    assert "420101********123X" in contacts_visible

    # 2) JSON API：/api/vip/reminders、/api/vip/status、/api/status
    for ep in ("/api/vip/reminders", "/api/vip/status", "/api/status"):
        raw = json.dumps(client.get(ep).get_json(), ensure_ascii=False)
        assert not _RAW_PHONE_RE.search(raw), f"raw phone leaked on {ep}"
        assert not _RAW_ID_RE.search(raw), f"raw id leaked on {ep}"
        assert SYNTH_VIN in raw
        assert "合成黑金车主甲" in raw

    # 3) 跟踪多维表字段、提醒卡片、飞书待办、守护告警
    fields = tb._task_business_fields(
        {
            "task_code": "TK_PRIV_001",
            "vin": SYNTH_VIN,
            "name": "合成黑金车主甲",
            "vip_attrs": f"大客户 证件{SYNTH_ID}",
            "driver_name": "合成用车人乙",
            "driver_phone": SYNTH_PHONE,
            "owner_name": "合成黑金车主甲",
            "owner_phone": SYNTH_PHONE_2,
            "store_name": "武汉光谷示范店",
        }
    )
    assert fields["VIN"] == SYNTH_VIN
    assert fields["客户姓名"] == "合成黑金车主甲"
    assert fields["用车人名称"] == "合成用车人乙"
    assert fields["车主名称"] == "合成黑金车主甲"
    assert fields["用车人电话"] == "138****5678"
    assert fields["车主电话"] == "139****4321"
    assert SYNTH_ID not in fields["VIP属性"] and "420101********123X" in fields["VIP属性"]

    card = fc.build_vip_alert_card(
        {
            "store_name": "武汉光谷示范店",
            "vin": SYNTH_VIN,
            "name": "合成黑金车主甲",
            "vip_attrs": f"联系{SYNTH_PHONE} 证件{SYNTH_ID}",
            "task_code": "TK_PRIV_001",
        }
    )
    card_json = json.dumps(card, ensure_ascii=False)
    assert SYNTH_PHONE not in card_json and SYNTH_ID not in card_json
    assert SYNTH_VIN in card_json and "合成黑金车主甲" in card_json

    todo_payload = mn.build_vip_todo_payload(
        {
            "vin": SYNTH_VIN,
            "plate": "鄂A88001",
            "name": "合成黑金车主甲",
            "store_name": "武汉光谷示范店",
            "vip_attrs": f"备联{SYNTH_PHONE} 证件{SYNTH_ID}",
        },
        role="supervisor",
    )
    assert SYNTH_PHONE not in todo_payload["description"] and SYNTH_ID not in todo_payload["description"]
    assert SYNTH_VIN in todo_payload["description"] and "合成黑金车主甲" in todo_payload["description"]

    wd_msgs: list[str] = []
    monkeypatch.setattr(hw, "STATE_PATH", tmp_path / "wd_priv.json")
    monkeypatch.setattr(hw, "NOTIFY_RULES_PATH", tmp_path / "no_rules.json")
    monkeypatch.setattr(hw, "resolve_alert_open_id", lambda: "ou_sup_1")
    monkeypatch.setattr(hw, "send_text_message", lambda oid, text: wd_msgs.append(text) or {"message_id": "om_1"})
    hw.maybe_alert(
        {"healthy": True, "fail_streak": 1, "last_alert_at": 0},
        ok=False,
        detail=f"超时 联系人{SYNTH_PHONE} 证件{SYNTH_ID}",
        url="http://127.0.0.1:9002/api/vip/status",
        cooldown_sec=60,
    )
    assert len(wd_msgs) == 1
    assert SYNTH_PHONE not in wd_msgs[0] and SYNTH_ID not in wd_msgs[0]
    assert "138****5678" in wd_msgs[0] and "420101********123X" in wd_msgs[0]

    # 4) Excel 导入：脱敏车主/用车人手机号，完整保留 VIN 与姓名
    src_xlsx = tmp_path / "maint.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "客户回访任务中心"
    ws.append(["VIN", "任务编码", "任务类型", "创建日期", "车主名称", "车主电话", "用车人名称", "用车人电话"])
    ws.append([SYNTH_VIN, "TK_IMP_1", "首保招揽", "2026-12-30", "合成黑金车主甲", SYNTH_PHONE, "合成用车人乙", SYNTH_PHONE_2])
    wb.save(src_xlsx)
    tasks = ie.import_maintenance_reminder_xlsx(src_xlsx)
    assert tasks[0]["vin"] == SYNTH_VIN
    assert tasks[0]["owner_name"] == "合成黑金车主甲"
    assert tasks[0]["driver_name"] == "合成用车人乙"
    assert tasks[0]["owner_phone"] == "138****5678"
    assert tasks[0]["driver_phone"] == "139****4321"
