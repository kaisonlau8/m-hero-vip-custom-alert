"""VIP 保养提醒五级角色权限（admin / readonly_admin / supervisor / store / user）与行级隔离单测（全合成数据）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import bitable_sync
import directory_sync as ds
import dms_client
import match_and_notify as mn
import web_console as wc

VIN_D1 = "SYNTHRBACVIP00001"
VIN_D2 = "SYNTHRBACVIP00002"


def _setup_vip_rbac_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vip_cache_path = tmp_path / "vip_cache.json"
    sent_tasks_path = tmp_path / "sent_tasks.json"
    dms_dir = tmp_path / "dms_hub"
    dms_dir.mkdir(parents=True, exist_ok=True)

    vip_cache_path.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-30 00:00:00",
                "count": 2,
                "by_vin": {
                    VIN_D1: {"vin": VIN_D1, "name": "合成VIP车主甲", "vip_level": "S级", "series": "全新M817"},
                    VIN_D2: {"vin": VIN_D2, "name": "合成VIP车主乙", "vip_level": "A级", "series": "猛士917"},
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
                        "task_code": "TK_D1",
                        "vin": VIN_D1,
                        "store_code": "D001",
                        "store_name": "武汉光谷示范店",
                        "region": "华中区",
                        "task_type": "首保招揽",
                        "due_at": "2026-12-31",
                    },
                    {
                        "task_code": "TK_D2",
                        "vin": VIN_D2,
                        "store_code": "D002",
                        "store_name": "上海浦东示范店",
                        "region": "华东区",
                        "task_type": "定保邀约",
                        "due_at": "2027-01-02",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sent_tasks_path.write_text(json.dumps({"tasks": {}}, ensure_ascii=False), encoding="utf-8")

    policy_file = tmp_path / "permissions-policy.json"
    from mhero_auth import policy as mpolicy

    mpolicy.save_account_binding(str(policy_file), "sup_hz", regions=["华中区"])
    mpolicy.save_account_binding(str(policy_file), "store_d1", store_codes=["D001"])
    mpolicy.save_account_binding(str(policy_file), "store_empty", store_codes=[])

    monkeypatch.setattr(bitable_sync, "VIP_CACHE_PATH", vip_cache_path)
    monkeypatch.setattr(mn, "SENT_TASKS_PATH", sent_tasks_path)
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(dms_dir))
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    monkeypatch.delenv("VIP_DEV_ROLE", raising=False)
    monkeypatch.delenv("VIP_DEV_STORE_CODES", raising=False)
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
                    "supervisor": {"name": "张督导", "open_id": "ou_sup_1"},
                    "service_manager": {"name": "李经理", "open_id": "ou_mgr_1"},
                },
                {
                    "code": "D002",
                    "name": "上海浦东示范店",
                    "region": "华东区",
                    "supervisor": {"name": "王督导", "open_id": "ou_sup_2"},
                    "service_manager": {"name": "赵经理", "open_id": "ou_mgr_2"},
                },
            ],
            "regions": ["华中区", "华东区"],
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
            "record_count": 2,
        },
    )

    auth = wc.app.extensions["mhero_auth"]
    monkeypatch.setattr(auth.cfg, "mode", "on")
    monkeypatch.setattr(auth.cfg, "session_secret", "v" * 48)
    monkeypatch.setattr(auth.cfg, "base_url", "https://sso-after-sales.m-hero.com/vip")
    monkeypatch.setattr(auth.cfg, "issuer", "https://sso.example.invalid")
    monkeypatch.setattr(auth.cfg, "client_id", "cid")
    monkeypatch.setattr(auth.cfg, "client_secret", "csec")
    monkeypatch.setattr(auth.cfg, "policy_file", str(policy_file))
    monkeypatch.setattr(auth.cfg, "require_app", True)
    return auth


def _cookie(auth, name: str, role: str, *, ga: bool = False) -> str:
    return auth._sign(
        {
            "app": "vip",
            "sub": name,
            "name": name,
            "dn": name,
            "em": "",
            "role": role,
            "exp": auth.cfg.clock() + 3600,
            "rv": auth.cfg.clock() + 3600,
            "ap": ["vip"],
            "ga": ga,
            "gr": role == "readonly_admin",
            "iat": auth.cfg.clock(),
        }
    )


def test_vip_five_role_rbac_and_store_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    auth = _setup_vip_rbac_env(tmp_path, monkeypatch)
    client = wc.app.test_client()

    # ── 1) admin: 全读写，手动触发与手动同步 UI 已下线 ────────────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "adm1", "admin", ga=True))
    dash_adm = client.get("/").get_data(as_text=True)
    assert 'id="btn-vip-pipeline"' not in dash_adm and 'id="btn-vip-sync"' not in dash_adm
    assert 'href="/notifications"' in dash_adm and 'href="/contacts"' in dash_adm
    assert VIN_D1 in dash_adm and VIN_D2 in dash_adm
    assert client.get("/notifications").status_code == 200
    notif_adm = client.get("/notifications").get_data(as_text=True)
    assert 'id="vip-national-card"' in notif_adm and 'id="btn-vip-nat-add"' in notif_adm
    assert client.get("/contacts").status_code == 200
    contacts_adm = client.get("/contacts").get_data(as_text=True)
    assert "前往猛士联络人维护" in contacts_adm
    assert 'href="https://sso-after-sales.m-hero.com/contacts/"' in contacts_adm
    assert 'action="/contacts/sync"' not in contacts_adm and "全国收件人" not in contacts_adm and 'id="btn-vip-nat-add"' not in contacts_adm
    assert client.get("/api/vip/reminders").get_json()["total"] == 2
    for gone_ep in ("/api/vip/sync", "/api/vip/crawl", "/api/vip/pipeline", "/api/vip/scheduler/start", "/api/vip/scheduler/stop", "/contacts/sync"):
        assert client.post(gone_ep, json={}).status_code == 404
    for method in ("post", "put", "patch", "delete"):
        r_store = getattr(client, method)("/api/contacts/store", json={"code": "D001", "manager_name": "测试"})
        assert r_store.status_code == 403
        assert "猛士联络人" in r_store.get_json()["error"]

    # ── 2) readonly_admin: 全国全量只读 + 零写入 ──────────────────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "ro1", "readonly_admin"))
    dash_ro = client.get("/").get_data(as_text=True)
    assert 'id="btn-vip-pipeline"' not in dash_ro and 'id="btn-vip-sync"' not in dash_ro
    assert 'href="/notifications"' in dash_ro and 'href="/contacts"' in dash_ro
    assert VIN_D1 in dash_ro and VIN_D2 in dash_ro
    notif_ro = client.get("/notifications").get_data(as_text=True)
    assert 'id="vip-national-card"' in notif_ro and 'id="btn-vip-nat-add"' not in notif_ro and "data-vnat-edit=" not in notif_ro
    assert client.get("/api/vip/reminders").get_json()["total"] == 2
    contacts_ro = client.get("/contacts").get_data(as_text=True)
    assert 'action="/contacts/sync"' not in contacts_ro and 'id="btn-vip-nat-add"' not in contacts_ro and "全国收件人" not in contacts_ro
    for ep in ("/api/todo-settings", "/api/contacts/national", "/api/contacts/store"):
        assert client.post(ep, json={}).status_code == 403

    # ── 3) supervisor: 全国可读对标 + 零写入 + 隐藏通知管理 ──────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "sup_hz", "supervisor"))
    dash_sup = client.get("/").get_data(as_text=True)
    assert VIN_D1 in dash_sup and VIN_D2 in dash_sup
    assert 'href="/notifications"' not in dash_sup
    assert 'href="/contacts"' in dash_sup
    assert 'id="btn-vip-pipeline"' not in dash_sup
    assert client.get("/api/vip/reminders").get_json()["total"] == 2
    assert client.get("/stores/D002").status_code == 200
    assert client.get("/contacts").status_code == 200
    contacts_sup = client.get("/contacts").get_data(as_text=True)
    assert 'href="/notifications"' not in contacts_sup
    assert "前往猛士联络人维护" in contacts_sup and "全国收件人" not in contacts_sup
    for blocked in ("/notifications", "/api/todo-settings", "/api/contacts/national"):
        assert client.get(blocked).status_code == 403
    for ep in ("/api/todo-settings", "/api/notifications/rules", "/api/contacts/national", "/api/contacts/store"):
        assert client.post(ep, json={}).status_code == 403

    # ── 4) store(D001): 严格行级隔离 + 零写入 ────────────────────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "store_d1", "store"))
    dash_st = client.get("/").get_data(as_text=True)
    assert VIN_D1 in dash_st
    assert VIN_D2 not in dash_st
    assert "上海浦东示范店" not in dash_st
    assert 'href="/notifications"' not in dash_st and 'href="/contacts"' not in dash_st
    assert 'id="btn-vip-pipeline"' not in dash_st

    rem_st = client.get("/api/vip/reminders").get_json()
    assert rem_st["ok"] is True
    assert rem_st["total"] == 1
    assert [it["vin"] for it in rem_st["items"]] == [VIN_D1]

    st_status = client.get("/api/vip/status").get_json()
    assert st_status["vip_count"] == 1
    assert st_status["dms_hub"]["record_count"] == 1

    assert client.get("/stores/D001").status_code == 200
    assert client.get("/stores/D002").status_code == 403
    for blocked in ("/contacts", "/notifications", "/api/todo-settings"):
        assert client.get(blocked).status_code == 403
    assert client.post("/api/todo-settings", json={}).status_code == 403

    # ── 4b) store(空绑定): 友好空态，绝不回退全量 ────────────────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "store_empty", "store"))
    empty_dash = client.get("/").get_data(as_text=True)
    assert "暂未绑定所属门店" in empty_dash
    assert VIN_D1 not in empty_dash and VIN_D2 not in empty_dash
    assert client.get("/api/vip/reminders").get_json()["items"] == []
    assert client.get("/api/vip/status").get_json()["vip_count"] == 0
    assert client.get("/stores/D001").status_code == 403

    # ── 5) user: 仅全国/区域/门店汇总概览，单客/单车接口 403 ──────
    client.set_cookie(auth.cfg.cookie_name, _cookie(auth, "usr1", "user"))
    dash_u = client.get("/").get_data(as_text=True)
    assert "区域汇总概览" in dash_u and "门店汇总概览" in dash_u
    assert "华中区" in dash_u and "华东区" in dash_u
    assert VIN_D1 not in dash_u and VIN_D2 not in dash_u
    assert "合成VIP车主甲" not in dash_u and "合成VIP车主乙" not in dash_u
    assert 'id="vip-reminders-card"' not in dash_u
    assert 'href="/notifications"' not in dash_u and 'href="/contacts"' not in dash_u
    for blocked in ("/api/vip/reminders", "/stores/D001", "/contacts", "/notifications", "/api/todo-settings"):
        assert client.get(blocked).status_code == 403
    assert client.post("/api/todo-settings", json={}).status_code == 403
