"""VIP 保养提醒单店详情页 /stores/<store_code>、7 系统切换栏与全站门店直链测试（全合成数据）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import bitable_sync
import directory_sync as ds
import dms_client
import match_and_notify as mn
import web_console as wc

SYNTH_PHONE = "13900135678"
SYNTH_ID = "42010119900101123X"
SYNTH_VIN_1 = "SYNTHVIPST0000001"
SYNTH_VIN_2 = "SYNTHVIPST0000002"
SYNTH_VIN_3 = "SYNTHVIPST0000003"


def _build_store_groups_fixtures(tmp_path: Path) -> tuple[Path, Path]:
    export_path = tmp_path / "store_groups.json"
    export_path.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [
                    {
                        "code": "D001",
                        "name": "武汉光谷示范店",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "status": "active",
                        "store_type": "直营店",
                        "store_func": "用户中心",
                        "legacy_code": "OLD_D001",
                        "supervisor_name": "张督导",
                        "service_manager_names": ["李经理"],
                        "aliases": ["武汉光谷旧称"],
                    },
                    {
                        "code": "D002",
                        "name": "深圳空态示范店",
                        "region": "华南区",
                        "province": "广东省",
                        "city": "深圳市",
                        "status": "active",
                        "store_type": "代理店",
                        "store_func": "交付服务中心",
                        "supervisor_name": "陈督导",
                        "service_manager_names": ["林经理"],
                        "aliases": [],
                    },
                ],
                "store_mappings": {},
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "store_groups.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL DEFAULT '',
            province TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            store_type TEXT NOT NULL DEFAULT '',
            store_func TEXT NOT NULL DEFAULT '',
            legacy_code TEXT NOT NULL DEFAULT '',
            supervisor_name TEXT NOT NULL DEFAULT '',
            service_managers_json TEXT NOT NULL DEFAULT '[]'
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
        """
        INSERT INTO canonical_stores
        (code, name, region, province, city, status, store_type, store_func, legacy_code, supervisor_name, service_managers_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "D001",
            "武汉光谷示范店",
            "华中区",
            "湖北省",
            "武汉市",
            "active",
            "直营店",
            "用户中心",
            "OLD_D001",
            "张督导",
            json.dumps(["李经理"], ensure_ascii=False),
        ),
    )
    conn.execute(
        """
        INSERT INTO owner_profiles
        (owner_id, customer_name, name_masked, phone, primary_store_code, primary_store_name, primary_region)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("CUST_VIP_ST_1", "合成黑金车主甲", "合**", SYNTH_PHONE, "D001", "武汉光谷示范店", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO owner_profiles
        (owner_id, customer_name, name_masked, phone, primary_store_code, primary_store_name, primary_region)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("CUST_VIP_ST_3", "合成常驻VIP丙", "合**", "13700137777", "D001", "武汉光谷示范店", "华中区"),
    )
    conn.execute(
        """
        INSERT INTO vehicle_attribution
        (vin, plate, owner_id, owner_name, aftersales_series, series, model, target_code, own_store_code, own_store_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (SYNTH_VIN_1, "鄂A88101", "CUST_VIP_ST_1", "合成黑金车主甲", "全新M817", "M817", "M817旗舰", "D001", "D001", "武汉光谷示范店"),
    )
    conn.execute(
        """
        INSERT INTO vehicle_attribution
        (vin, plate, owner_id, owner_name, aftersales_series, series, model, target_code, own_store_code, own_store_name)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (SYNTH_VIN_3, "鄂A88103", "CUST_VIP_ST_3", "合成常驻VIP丙", "猛士917", "917", "917高地版", "D001", "D001", "武汉光谷示范店"),
    )
    conn.commit()
    conn.close()
    return export_path, db_path


def test_vip_store_detail_cross_links_and_sitewide_store_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    export_path, db_path = _build_store_groups_fixtures(tmp_path)
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(export_path))
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(db_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")
    try:
        from mhero_auth import store_groups as _sg

        _sg.reset_cache()
    except ImportError:
        pass

    vip_cache_path = tmp_path / "vip_cache.json"
    sent_tasks_path = tmp_path / "sent_tasks.json"
    dms_dir = tmp_path / "dms_hub"
    dms_dir.mkdir(parents=True, exist_ok=True)

    vip_cache_path.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-30 00:00:00",
                "count": 3,
                "by_vin": {
                    SYNTH_VIN_1: {
                        "vin": SYNTH_VIN_1,
                        "name": "合成黑金车主甲",
                        "vip_level": "S级",
                        "customer_category": "战略客户",
                        "vip_attrs": f"备注 {SYNTH_PHONE} {SYNTH_ID}",
                        "series": "全新M817",
                    },
                    SYNTH_VIN_2: {
                        "vin": SYNTH_VIN_2,
                        "name": "合成历史车主乙",
                        "vip_level": "A级",
                        "customer_category": "核心车主",
                        "vip_attrs": "年度保养",
                        "series": "猛士917",
                    },
                    SYNTH_VIN_3: {
                        "vin": SYNTH_VIN_3,
                        "name": "合成常驻VIP丙",
                        "vip_level": "B级",
                        "customer_category": "重点车主",
                        "vip_attrs": "无待办仅归属",
                        "series": "猛士917",
                    },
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
                        "task_code": "TK_D001_01",
                        "vin": SYNTH_VIN_1,
                        "store_code": "D001",
                        "store_name": "武汉光谷示范店",
                        "region": "华中区",
                        "task_type": f"首保招揽 {SYNTH_PHONE}",
                        "due_at": "2026-12-31",
                    }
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
                    "TK_D001_02": {
                        "vin": SYNTH_VIN_2,
                        "sent_at": "2026-12-29 09:05:00",
                        "name": "合成历史车主乙",
                        "store_code": "D001",
                        "store_name": "武汉光谷示范店",
                        "region": "华中区",
                        "vip_level": "A级",
                        "recipients": ["张督导"],
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(bitable_sync, "VIP_CACHE_PATH", vip_cache_path)
    monkeypatch.setattr(mn, "SENT_TASKS_PATH", sent_tasks_path)
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(dms_dir))
    monkeypatch.setattr(dms_client, "_CACHE", {"sig": None, "payload": None})
    monkeypatch.setattr(
        ds,
        "load_directory",
        lambda: {
            "stores": [
                {
                    "code": "D001",
                    "name": "武汉光谷示范店",
                    "region": "华中区",
                    "province": "湖北省",
                    "city": "武汉市",
                    "supervisor": {"name": "张督导", "phone": SYNTH_PHONE, "open_id": "ou_sup_1"},
                    "service_manager": {"name": "李经理", "phone": SYNTH_PHONE, "open_id": "ou_mgr_1"},
                    "service_managers": [{"name": "李经理", "phone": SYNTH_PHONE, "open_id": "ou_mgr_1"}],
                },
                {
                    "code": "D002",
                    "name": "深圳空态示范店",
                    "region": "华南区",
                    "province": "广东省",
                    "city": "深圳市",
                    "supervisor": {"name": "陈督导", "open_id": "ou_sup_2"},
                    "service_manager": {"name": "林经理", "open_id": "ou_mgr_2"},
                },
            ],
            "regions": ["华中区", "华南区"],
        },
    )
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

    client = wc.app.test_client()
    pub_hdrs = {"X-Forwarded-Host": "sso-after-sales.m-hero.com", "X-Forwarded-Prefix": "/vip"}

    # 1) /stores/d001 单店页：7 系统切换栏 + VIP 提醒明细 + 本店归属 VIP 客户 + 脱敏红线
    r_detail = client.get("/stores/d001", headers=pub_hdrs)
    assert r_detail.status_code == 200
    detail_html = r_detail.get_data(as_text=True)

    for expected_url in (
        "https://sso-after-sales.m-hero.com/segments/stores/D001",
        "https://sso-after-sales.m-hero.com/contacts/stores/D001",
        "https://sso-after-sales.m-hero.com/timeout/stores/D001",
        "https://sso-after-sales.m-hero.com/report/stores/D001",
        "https://sso-after-sales.m-hero.com/nss/stores/D001",
        "https://sso-after-sales.m-hero.com/accident/stores/D001",
        "https://sso-after-sales.m-hero.com/vip/stores/D001",
    ):
        assert f'href="{expected_url}"' in detail_html
    assert 'class="store-cross-link is-active"' in detail_html

    assert "武汉光谷示范店" in detail_html
    assert "直营店" in detail_html and "用户中心" in detail_html
    assert "张督导" in detail_html and "李经理" in detail_html
    assert f'href="https://sso-after-sales.m-hero.com/segments/vehicles/{SYNTH_VIN_1}"' in detail_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/CUST_VIP_ST_1"' in detail_html
    assert f'href="https://sso-after-sales.m-hero.com/segments/vehicles/{SYNTH_VIN_2}"' in detail_html
    assert f'href="https://sso-after-sales.m-hero.com/segments/vehicles/{SYNTH_VIN_3}"' in detail_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/CUST_VIP_ST_3"' in detail_html
    assert "139****5678" in detail_html
    assert "420101********123X" in detail_html
    assert SYNTH_PHONE not in detail_html
    assert SYNTH_ID not in detail_html
    assert "13700137777" not in detail_html

    # 2) 空态在网店 & 未知门店码返回 HTTP 200 且保留 7 系统切换栏
    r_empty = client.get("/stores/D002", headers=pub_hdrs)
    assert r_empty.status_code == 200
    empty_html = r_empty.get_data(as_text=True)
    assert "深圳空态示范店" in empty_html
    assert "本店当前暂无待跟进或已发送的 VIP 保养提醒记录" in empty_html
    assert "https://sso-after-sales.m-hero.com/segments/stores/D002" in empty_html

    r_unk = client.get("/stores/UNKNOWN_VIP_999", headers=pub_hdrs)
    assert r_unk.status_code == 200
    unk_html = r_unk.get_data(as_text=True)
    assert "未收录门店" in unk_html
    assert "UNKNOWN_VIP_999" in unk_html
    assert "https://sso-after-sales.m-hero.com/segments/stores/UNKNOWN_VIP_999" in unk_html

    # 3) 全站 / 与 /contacts 门店名直链 /stores/<CODE>（Nginx sub_filter 重写为 /vip/stores/<CODE> 无双前缀）
    for route in ("/", "/contacts"):
        page_html = client.get(route, headers=pub_hdrs).get_data(as_text=True)
        assert 'href="/stores/D001"' in page_html
        rewritten = page_html.replace('href="/', 'href="/vip/')
        assert 'href="/vip/stores/D001"' in rewritten
        assert "/vip/vip/" not in rewritten

    # 4) /api/vip/reminders 网关前缀感知：公网带前缀返回 /vip/stores/D001，本地返回 /stores/D001
    api_pub = client.get("/api/vip/reminders", headers=pub_hdrs).get_json()
    assert api_pub["ok"] is True
    assert all(it["store_code"] == "D001" for it in api_pub["items"])
    assert all(it["store_url"] == "/vip/stores/D001" for it in api_pub["items"])

    api_local = client.get("/api/vip/reminders").get_json()
    assert all(it["store_url"] == "/stores/D001" for it in api_local["items"])

    # 5) AGENTS.md 视觉与四不写检查
    for html in (detail_html, empty_html, unk_html):
        visible = html.split("<body", 1)[1].split("<script", 1)[0]
        for forbidden in ("▼", "▾", "ant-page-header-sub", "SQLite", "JSON", "open_id", "脱敏"):
            assert forbidden not in visible

    # 6) 禁用 store_groups 时优雅降级
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    r_deg = client.get("/stores/D001", headers=pub_hdrs)
    assert r_deg.status_code == 200
    deg_html = r_deg.get_data(as_text=True)
    assert "武汉光谷示范店" in deg_html
    assert "https://sso-after-sales.m-hero.com/accident/stores/D001" in deg_html
