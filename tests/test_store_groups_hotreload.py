"""VIP 保养提醒 × mhero_auth.store_groups 实时门店关联热更新测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import directory_sync as ds
import match_and_notify as mn
from mhero_auth import store_groups


def _write_groups_snapshot(path: Path, *, target_code: str, target_name: str, target_region: str, bump_mtime: float = 0.0) -> None:
    payload = {
        "generated_at": "2026-12-30 09:30:00",
        "stores": [
            {
                "code": "D001",
                "name": "武汉光谷用户中心",
                "region": "华中区",
                "aliases": ["武汉光谷旧店"],
                "segments": ["直营门店"],
            },
            {
                "code": "D002",
                "name": "上海浦东用户中心",
                "region": "华东区",
                "aliases": ["上海浦东旧店"],
                "segments": ["直营门店"],
            },
        ],
        "segments": [{"slug": "direct", "name": "直营门店"}],
        "store_mappings": {
            "老销售门店": {
                "raw_name": "老销售门店",
                "raw_code": "OLD888",
                "status": "mapped",
                "target_code": target_code,
                "target_name": target_name,
                "target_region": target_region,
            },
            "虚拟测试店": {
                "raw_name": "虚拟测试店",
                "raw_code": "NON001",
                "status": "non_store",
                "target_code": "",
                "target_name": "",
                "target_region": "",
            },
        },
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if bump_mtime:
        st = path.stat()
        os.utime(path, (st.st_atime + bump_mtime, st.st_mtime + bump_mtime))


def _directory_fixture() -> dict:
    return {
        "synced_at": "2026-12-30 08:00:00",
        "stores": [
            {
                "code": "D001",
                "name": "武汉光谷用户中心",
                "region": "华中区",
                "supervisor": {"name": "张华中", "phone": "13800000011", "open_id": "ou_sup_hz"},
                "service_manager": {"name": "李光谷", "phone": "13800000001", "open_id": "ou_mgr_d1"},
                "service_managers": [{"name": "李光谷", "phone": "13800000001", "open_id": "ou_mgr_d1"}],
            },
            {
                "code": "D002",
                "name": "上海浦东用户中心",
                "region": "华东区",
                "supervisor": {"name": "王华东", "phone": "13800000012", "open_id": "ou_sup_hd"},
                "service_manager": {"name": "陈浦东", "phone": "13800000002", "open_id": "ou_mgr_d2"},
                "service_managers": [{"name": "陈浦东", "phone": "13800000002", "open_id": "ou_mgr_d2"}],
            },
        ],
        "regions": ["华中区", "华东区"],
    }


def _recipients_fixture() -> list[dict]:
    return [
        {
            "name": "张华中",
            "open_id": "ou_sup_hz",
            "role": "supervisor",
            "regions": ["华中区"],
            "levels": ["黑金VIP"],
        },
        {
            "name": "王华东",
            "open_id": "ou_sup_hd",
            "role": "supervisor",
            "regions": ["华东区"],
            "levels": ["黑金VIP"],
        },
    ]


class _StubTodoResult:
    def __init__(self, guid: str) -> None:
        self.ok = True
        self.action = "created"
        self.task_guid = guid
        self.error = ""
        self.permission_missing = False


class _StubTodoClient:
    def __init__(self) -> None:
        self.created: list[tuple[list[str], str]] = []

    def upsert_todo(self, existing_guid, *, summary, assignee_open_ids, **kwargs):
        self.created.append((list(assignee_open_ids), summary))
        return _StubTodoResult(f"guid_{len(self.created)}")


def test_vip_match_and_notify_hot_reloads_store_groups_mapping(tmp_path: Path, monkeypatch):
    """修改 store_groups.json 后，不重启、不修改 DMS 原始任务，VIP 匹配、区域督导与门店联络人立即热切换。"""
    sg_path = tmp_path / "store_groups.json"
    _write_groups_snapshot(
        sg_path,
        target_code="D001",
        target_name="武汉光谷用户中心",
        target_region="华中区",
    )
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(sg_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    store_groups.reset_cache()

    monkeypatch.setattr(mn, "SENT_TASKS_PATH", tmp_path / "sent_tasks.json")
    monkeypatch.setattr(mn, "TODO_SETTINGS_PATH", tmp_path / "todo_settings.json")
    monkeypatch.setattr(mn, "NOTIFY_RULES_PATH", tmp_path / "no_notify_rules.json")
    monkeypatch.setattr(mn, "load_directory", _directory_fixture)
    monkeypatch.setattr(mn, "load_national_recipients", lambda: [])
    monkeypatch.setattr(mn.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": f"rec_{item['store_code']}", "created": True, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "set_alert_triggered", lambda rid, message_id="": None)

    sent_cards: list[tuple[str, dict]] = []
    monkeypatch.setattr(mn, "send_card_message", lambda oid, card: sent_cards.append((oid, card)) or {"message_id": f"om_{oid}"})

    vip_cache = {
        "VIPVIN0001": {"name": "赵车主", "vip_level": "黑金VIP", "series": "M817"},
        "VIPVIN0002": {"name": "钱车主", "vip_level": "黑金VIP", "series": "M817"},
    }
    raw_tasks_1 = [
        {
            "task_code": "TK_HOT_1",
            "vin": "VIPVIN0001",
            "store_code": "OLD888",
            "store_name": "老销售门店（T）",
            "region": "旧大区",
            "task_type": "首保招揽",
            "due_at": "2026-12-31",
        },
        {
            "task_code": "TK_NON_1",
            "vin": "VIPVIN0002",
            "store_code": "NON001",
            "store_name": "虚拟测试店",
            "region": "华中区",
            "task_type": "首保招揽",
            "due_at": "2026-12-31",
        },
    ]

    # ── 阶段 1：映射到 D001（武汉光谷用户中心 · 华中区），虚拟测试店标记为 non_store 自动跳过 ──
    matched_1 = mn.match_vip_tasks(raw_tasks_1, vip_cache)
    assert matched_1[0]["store_code"] == "D001"
    assert matched_1[0]["store_name"] == "武汉光谷用户中心"
    assert matched_1[0]["region"] == "华中区"

    todo1 = _StubTodoClient()
    res1 = mn.notify_matches(
        matched_1,
        _recipients_fixture(),
        dry_run=False,
        todo_client=todo1,
        todo_settings={"todo_for_supervisor": True, "todo_for_store": True},
    )
    assert res1["sent"] == 1
    assert res1["skipped_no_recipient"] == 1
    assert [oid for oid, _ in sent_cards] == ["ou_sup_hz"]
    assert [oids[0] for oids, _ in todo1.created] == ["ou_sup_hz", "ou_mgr_d1"]
    assert "武汉光谷用户中心" in todo1.created[1][1]

    # ── 阶段 2：直接改写 store_groups.json 改映射到 D002（上海浦东用户中心 · 华东区），不重启不清缓存 ──
    _write_groups_snapshot(
        sg_path,
        target_code="D002",
        target_name="上海浦东用户中心",
        target_region="华东区",
        bump_mtime=5.0,
    )

    sent_cards.clear()
    raw_tasks_2 = [{**raw_tasks_1[0], "task_code": "TK_HOT_2"}]
    matched_2 = mn.match_vip_tasks(raw_tasks_2, vip_cache)
    assert matched_2[0]["store_code"] == "D002"
    assert matched_2[0]["store_name"] == "上海浦东用户中心"
    assert matched_2[0]["region"] == "华东区"

    todo2 = _StubTodoClient()
    res2 = mn.notify_matches(
        matched_2,
        _recipients_fixture(),
        dry_run=False,
        todo_client=todo2,
        todo_settings={"todo_for_supervisor": True, "todo_for_store": True},
    )
    assert res2["sent"] == 1
    assert [oid for oid, _ in sent_cards] == ["ou_sup_hd"]
    assert [oids[0] for oids, _ in todo2.created] == ["ou_sup_hd", "ou_mgr_d2"]
    assert "上海浦东用户中心" in todo2.created[1][1]

    store_groups.reset_cache()


def test_vip_graceful_fallback_when_store_groups_disabled(monkeypatch):
    """未启用或缺失 store_groups.json 时完全平滑降级。"""
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    store_groups.reset_cache()

    assert store_groups.is_available() is False
    task = {"store_code": "D001", "store_name": "武汉光谷用户中心", "region": "华中区"}
    assert ds.apply_store_groups_to_task(task) == task
    store_groups.reset_cache()
