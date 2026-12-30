"""VIP 保养提醒仪表盘明细列表与「人 / 车」专属档案直链测试（全合成数据）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import bitable_sync
import dms_client
import match_and_notify as mn
import web_console as wc


def _build_synthetic_groups_db(db_path: Path) -> Path:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE owner_profiles (
            owner_id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL DEFAULT '',
            name_masked TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            primary_store_code TEXT NOT NULL DEFAULT '',
            primary_store_name TEXT NOT NULL DEFAULT '',
            primary_region TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE vehicle_attribution (
            vin TEXT PRIMARY KEY,
            plate TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL DEFAULT '',
            owner_name TEXT NOT NULL DEFAULT '',
            owner_name_masked TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            user_name TEXT NOT NULL DEFAULT '',
            user_name_masked TEXT NOT NULL DEFAULT '',
            aftersales_series TEXT NOT NULL DEFAULT '',
            series TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            target_code TEXT NOT NULL DEFAULT '',
            own_store_code TEXT NOT NULL DEFAULT '',
            own_store_name TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO canonical_stores (code, name, region) VALUES (?, ?, ?)",
        ("D001", "武汉光谷示范店", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO owner_profiles (owner_id, customer_name, name_masked, phone, primary_store_code, primary_store_name, primary_region)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("CUST_VIP_001", "合成黑金车主甲", "合**", "13900002222", "D001", "武汉光谷示范店", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO owner_profiles (owner_id, customer_name, name_masked, phone, primary_store_code, primary_store_name, primary_region)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("CUST_VIP_002", "合成尊享车主乙", "合**", "13900003333", "D001", "武汉光谷示范店", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO vehicle_attribution
        (vin, plate, owner_id, owner_name, aftersales_series, series, model, target_code, own_store_code, own_store_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("SYNTHVIP000000001", "鄂A88001", "CUST_VIP_001", "合成黑金车主甲", "全新M817", "M817", "M817旗舰", "D001", "D001", "武汉光谷示范店"),
    )
    conn.execute(
        """
        INSERT INTO vehicle_attribution
        (vin, plate, owner_id, owner_name, aftersales_series, series, model, target_code, own_store_code, own_store_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("SYNTHVIP000000002", "鄂A88002", "CUST_VIP_002", "合成尊享车主乙", "猛士917", "917", "917高地版", "D001", "D001", "武汉光谷示范店"),
    )
    conn.commit()
    conn.close()
    return db_path


def test_vip_dashboard_empty_state_and_populated_entity_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _build_synthetic_groups_db(tmp_path / "store_groups.sqlite3")
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(db_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    vip_cache_path = tmp_path / "vip_cache.json"
    sent_tasks_path = tmp_path / "sent_tasks.json"
    dms_dir = tmp_path / "dms_hub"
    dms_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bitable_sync, "VIP_CACHE_PATH", vip_cache_path)
    monkeypatch.setattr(mn, "SENT_TASKS_PATH", sent_tasks_path)
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(dms_dir))
    monkeypatch.setattr(dms_client, "_CACHE", {"sig": None, "payload": None})
    monkeypatch.setattr(
        wc,
        "get_hub_status",
        lambda: {
            "online": True,
            "ready": True,
            "synced_at": "2026-12-30 08:30:00",
            "snapshot_date": "2026-12-30",
            "record_count": 3,
        },
    )

    client = wc.app.test_client()

    # 1) 无记录时呈现规范空态，/api/vip/reminders 返回空列表
    r_empty = client.get("/")
    assert r_empty.status_code == 200
    empty_html = r_empty.get_data(as_text=True)
    assert "VIP 保养提醒明细" in empty_html
    assert "暂无待跟进或最近提醒的 VIP 车辆记录" in empty_html
    r_empty_api = client.get("/api/vip/reminders").get_json()
    assert r_empty_api == {"ok": True, "total": 0, "pending_count": 0, "sent_count": 0, "items": []}

    # 2) 写入合成 VIP 缓存、本地保养任务（1 条待提醒 + 1 条未入档案待提醒）与 1 条历史已提醒
    vip_cache_path.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-30 00:00:00",
                "count": 3,
                "by_vin": {
                    "SYNTHVIP000000001": {"vin": "SYNTHVIP000000001", "name": "合**", "vip_level": "黑金VIP", "series": "M817"},
                    "SYNTHVIP000000002": {"vin": "SYNTHVIP000000002", "name": "尊享乙", "vip_level": "S级", "series": "917"},
                    "SYNTHVIP000000003": {"vin": "SYNTHVIP000000003", "name": "未入档VIP丙", "vip_level": "A级", "series": "M817"},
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
                "record_count": 2,
                "records": [
                    {
                        "task_code": "TK_PENDING_01",
                        "vin": "SYNTHVIP000000001",
                        "store_code": "D001",
                        "store_name": "武汉光谷示范店",
                        "region": "华中区",
                        "task_type": "首保招揽",
                        "due_at": "2026-12-31",
                    },
                    {
                        "task_code": "TK_PENDING_03",
                        "vin": "SYNTHVIP000000003",
                        "store_code": "D001",
                        "store_name": "武汉光谷示范店",
                        "region": "华中区",
                        "task_type": "定保邀约",
                        "due_at": "2027-01-02",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sent_tasks_path.write_text(
        json.dumps(
            {
                "tasks": {
                    "TK_SENT_02": {
                        "vin": "SYNTHVIP000000002",
                        "sent_at": "2026-12-29 09:05:00",
                        "name": "尊享乙",
                        "region": "华中区",
                        "vip_level": "S级",
                        "recipients": ["张督导"],
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(dms_client, "_CACHE", {"sig": None, "payload": None})

    hdrs = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}
    html = client.get("/", headers=hdrs).get_data(as_text=True)
    api = client.get("/api/vip/reminders", headers=hdrs).get_json()

    assert api["ok"] is True
    assert api["total"] == 3
    assert api["pending_count"] == 2
    assert api["sent_count"] == 1

    by_vin = {item["vin"]: item for item in api["items"]}
    # 命中档案的待提醒 VIP：同时具备 vehicle_url 与 owner_url，且优先使用完整档案姓名
    assert by_vin["SYNTHVIP000000001"]["status"] == "pending"
    assert by_vin["SYNTHVIP000000001"]["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIP000000001"
    assert by_vin["SYNTHVIP000000001"]["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/CUST_VIP_001"
    assert by_vin["SYNTHVIP000000001"]["owner_name"] == "合成黑金车主甲"

    # 历史已提醒 VIP：补齐门店名、vehicle_url 与 owner_url
    assert by_vin["SYNTHVIP000000002"]["status"] == "sent"
    assert by_vin["SYNTHVIP000000002"]["store_name"] == "武汉光谷示范店"
    assert by_vin["SYNTHVIP000000002"]["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIP000000002"
    assert by_vin["SYNTHVIP000000002"]["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/CUST_VIP_002"

    # 未入底表 VIP：VIN 仍可跳车辆专属页，车主无死链
    assert by_vin["SYNTHVIP000000003"]["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIP000000003"
    assert by_vin["SYNTHVIP000000003"]["owner_url"] == ""
    assert by_vin["SYNTHVIP000000003"]["owner_name"] == "未入档VIP丙"

    # SSR HTML 包含全部精准直链且遵守 AGENTS.md
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIP000000001"' in html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/CUST_VIP_001"' in html
    assert ">合成黑金车主甲</a>" in html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/SYNTHVIP000000002"' in html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/CUST_VIP_002"' in html
    assert ">合成尊享车主乙</a>" in html
    assert "未入档VIP丙" in html
    assert "未入档VIP丙</a>" not in html
    assert 'data-ds-link="off"' in html

    visible = html.split("<body", 1)[1].split("<script>", 1)[0]
    for forbidden in ("▼", "▾", "ant-page-header-sub", "SQLite", "JSON", "open_id", "13900002222", "13900003333"):
        assert forbidden not in visible

    # 3) 禁用 store_groups 时优雅降级
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    degraded = client.get("/api/vip/reminders", headers=hdrs).get_json()
    assert degraded["ok"] is True
    assert degraded["total"] == 3
    assert all(item["owner_url"] == "" for item in degraded["items"])
    assert all(item["vehicle_url"].startswith("https://sso-after-sales.m-hero.com/segments/vehicles/") for item in degraded["items"])
