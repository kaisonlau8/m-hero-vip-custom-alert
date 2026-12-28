"""VIP 保养提醒飞书 Todo 集成测试（全离线 Mock HTTP，覆盖创建/幂等/降级/dry-run/test-phone/闭环完成）。"""

from __future__ import annotations

import io
import json
import sys
import types
import urllib.error
from pathlib import Path
from typing import Any

import pytest

# 离线测试环境可能未安装 playwright；仅用于允许导入 web_console.py（卡片回调不触及浏览器）
if "playwright.sync_api" not in sys.modules:
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        _pw = types.ModuleType("playwright")
        _pw_sync = types.ModuleType("playwright.sync_api")
        _pw_sync.Browser = object
        _pw_sync.Error = RuntimeError
        _pw_sync.Playwright = object
        _pw.sync_api = _pw_sync
        sys.modules.setdefault("playwright", _pw)
        sys.modules["playwright.sync_api"] = _pw_sync

import match_and_notify as mn
import web_console as wc
from mhero_auth.feishu_todo import (
    FeishuTodoClient,
    clear_permission_warning_cache,
    clear_token_cache,
    make_client_token,
    parse_due_ms,
)


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _sample_match(**overrides: Any) -> dict[str, Any]:
    base = {
        "task_code": "TK202612280001",
        "vin": "TESTVIN0000000001",
        "plate": "鄂A00001",
        "store_code": "D001",
        "store_name": "猛士示例一号店",
        "region": "华中区",
        "name": "示例车主",
        "customer_category": "重要客户",
        "vip_level": "黑金VIP",
        "vip_attrs": "大客户",
        "series": "M817",
        "aftersales_series": "全新M817",
        "task_type": "首保招揽",
        "task_status": "待处理",
        "driver_name": "示例用车人",
        "owner_name": "示例车主",
        "next_appointment_at": "2026-12-30 10:00",
        "due_at": "2026-12-31",
        "created_at": "2026-12-28",
    }
    base.update(overrides)
    return base


def _sample_recipients() -> list[dict[str, Any]]:
    return [
        {
            "name": "督导甲",
            "open_id": "ou_sup_1",
            "role": "supervisor",
            "regions": ["华中区"],
            "levels": ["黑金VIP"],
        },
        {
            "name": "管理员乙",
            "open_id": "ou_adm_1",
            "role": "admin",
            "regions": ["华中区"],
            "levels": ["黑金VIP"],
        },
    ]


def _sample_national() -> list[dict[str, Any]]:
    return [
        {
            "name": "全国丙",
            "open_id": "ou_nat_1",
            "phone": "13800000099",
            "levels": ["黑金VIP"],
        }
    ]


@pytest.fixture(autouse=True)
def _clean_todo_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clear_token_cache()
    clear_permission_warning_cache()
    monkeypatch.setattr(mn, "SENT_TASKS_PATH", tmp_path / "sent_tasks.json")
    monkeypatch.setattr(mn.time, "sleep", lambda _s: None)
    monkeypatch.setenv("APP_ID", "cli_test_vip_app")
    monkeypatch.setenv("APP_SECRET", "test_secret_value")
    monkeypatch.setenv("FEISHU_TODO_ENABLED", "1")
    monkeypatch.setenv("VIP_PUBLIC_BASE_URL", "https://console.example.test/vip")
    yield
    clear_token_cache()
    clear_permission_warning_cache()


def _install_fake_feishu_http(
    monkeypatch: pytest.MonkeyPatch,
    *,
    permission_denied: bool = False,
    patch_404: bool = False,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    seq = {"n": 0}

    def fake_urlopen(req, timeout=15):  # noqa: ARG001
        method = req.get_method()
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append({"method": method, "url": url, "body": body})

        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "t-fake-token", "expire": 7200})

        if permission_denied:
            raw = json.dumps(
                {
                    "code": 99991672,
                    "msg": "Access denied. One of the following scopes is required: [task:task:write]",
                }
            ).encode("utf-8")
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(raw))

        if method == "POST" and "/task/v2/tasks" in url:
            seq["n"] += 1
            guid = f"guid_vip_{seq['n']}"
            return _FakeHTTPResponse(
                {
                    "code": 0,
                    "data": {"task": {"guid": guid, "url": f"https://feishu.example.test/task/{guid}"}},
                }
            )

        if method == "PATCH" and "/task/v2/tasks/" in url:
            if patch_404:
                raw = json.dumps({"code": 1470404, "msg": "task not found"}).encode("utf-8")
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(raw))
            guid = url.split("/task/v2/tasks/")[1].split("?")[0]
            return _FakeHTTPResponse(
                {
                    "code": 0,
                    "data": {"task": {"guid": guid, "url": f"https://feishu.example.test/task/{guid}"}},
                }
            )

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return calls


def test_notify_matches_creates_todos_for_regional_and_national_and_is_idempotent(monkeypatch):
    calls = _install_fake_feishu_http(monkeypatch)
    sent_cards: list[tuple[str, dict]] = []
    triggered: list[tuple[str, str]] = []

    monkeypatch.setattr(mn, "send_card_message", lambda oid, card: sent_cards.append((oid, card)) or {"message_id": f"om_{oid}"})
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": "rec_sup_1", "created": True, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "set_alert_triggered", lambda rid, message_id="": triggered.append((rid, message_id)))
    monkeypatch.setattr(mn, "load_national_recipients", _sample_national)

    match = _sample_match()
    res = mn.notify_matches([match], _sample_recipients(), dry_run=False)

    assert res["sent"] == 1
    assert res["todos_created"] == 3
    assert res["todos_failed"] == 0
    assert [oid for oid, _ in sent_cards] == ["ou_sup_1", "ou_adm_1", "ou_nat_1"]
    assert triggered == [("rec_sup_1", "om_ou_sup_1")]

    # 验证 3 次 POST /task/v2/tasks 请求内容
    task_posts = [c for c in calls if c["method"] == "POST" and "/task/v2/tasks" in c["url"]]
    assert len(task_posts) == 3

    sup_body = task_posts[0]["body"]
    assert sup_body["summary"] == "VIP 保养提醒：示例车主（黑金VIP · 猛士示例一号店）"
    assert sup_body["members"] == [{"id": "ou_sup_1", "type": "user", "role": "assignee"}]
    assert sup_body["due"]["timestamp"] == parse_due_ms("2026-12-31")
    assert sup_body["origin"]["platform_i18n_name"]["zh_cn"] == "VIP 保养提醒"
    assert sup_body["origin"]["href"]["url"] == "https://console.example.test/vip"
    assert sup_body["client_token"] == make_client_token(
        "m-hero-vip-custom-alert",
        "TK202612280001:ou_sup_1",
        ["ou_sup_1"],
    )
    assert "已提醒门店" in sup_body["description"]

    nat_body = task_posts[2]["body"]
    assert nat_body["members"] == [{"id": "ou_nat_1", "type": "user", "role": "assignee"}]
    assert "全国抄送" in nat_body["description"]

    # sent_tasks.json 正确持久化 task_guids 与 tracking_records
    stored = mn.load_sent_tasks()["tasks"]["TK202612280001"]
    assert stored["task_guids"] == {
        "ou_sup_1": "guid_vip_1",
        "ou_adm_1": "guid_vip_2",
        "ou_nat_1": "guid_vip_3",
    }
    assert stored["tracking_records"] == {
        "rec_sup_1": {"open_id": "ou_sup_1", "task_guid": "guid_vip_1"}
    }

    # 第二次运行同一 task_code：不重复发卡也不重复创建 Todo，且保留已有 task_guids
    res2 = mn.notify_matches([match], _sample_recipients(), dry_run=False)
    assert res2["skipped_sent"] == 1
    assert res2["todos_created"] == 0
    assert len([c for c in calls if c["method"] == "POST" and "/task/v2/tasks" in c["url"]]) == 3
    assert mn.load_sent_tasks()["tasks"]["TK202612280001"]["task_guids"]["ou_sup_1"] == "guid_vip_1"


def test_notify_matches_non_blocking_on_permission_denied_99991672(monkeypatch):
    _install_fake_feishu_http(monkeypatch, permission_denied=True)
    monkeypatch.setattr(mn, "send_card_message", lambda oid, card: {"message_id": f"om_{oid}"})
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": "rec_1", "created": True, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "set_alert_triggered", lambda rid, message_id="": None)
    monkeypatch.setattr(mn, "load_national_recipients", lambda: [])

    res = mn.notify_matches([_sample_match()], _sample_recipients(), dry_run=False)
    assert res["sent"] == 1
    assert res["failed"] == 0
    assert res["todos_created"] == 0
    assert res["todos_failed"] == 2
    rec_actions = [r["todo_action"] for r in res["details"][0]["recipients"]]
    assert rec_actions == ["permission_denied", "permission_denied"]
    # IM 卡片依然落盘为已发送，无 task_guids 字段
    stored = mn.load_sent_tasks()["tasks"]["TK202612280001"]
    assert stored["recipients"] == ["督导甲", "管理员乙"]
    assert "task_guids" not in stored


def test_graceful_fallback_when_mhero_auth_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "mhero_auth.feishu_todo", None)
    monkeypatch.setattr(mn, "send_card_message", lambda oid, card: {"message_id": f"om_{oid}"})
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": "rec_1", "created": True, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "set_alert_triggered", lambda rid, message_id="": None)
    monkeypatch.setattr(mn, "load_national_recipients", lambda: [])

    res = mn.notify_matches([_sample_match()], _sample_recipients(), dry_run=False)
    assert res["sent"] == 1
    assert res["todos_created"] == 0
    assert res["todos_failed"] == 0

    close_res = mn.complete_todos_for_confirmation(task_code="TK202612280001", record_id="rec_1")
    assert close_res["ok"] is True
    assert close_res["completed"] == []


def test_dry_run_suppresses_all_todo_calls(monkeypatch):
    calls = _install_fake_feishu_http(monkeypatch)
    monkeypatch.setattr(mn, "send_card_message", lambda oid, card: (_ for _ in ()).throw(AssertionError("dry_run must not send")))
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": "", "created": False, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "load_national_recipients", _sample_national)

    class _BoomTodo:
        def upsert_todo(self, *args, **kwargs):
            raise AssertionError("dry_run must not invoke todo_client")

    res = mn.notify_matches([_sample_match()], _sample_recipients(), dry_run=True, todo_client=_BoomTodo())
    assert res["dry_run"] is True
    assert res["sent"] == 0
    assert res["todos_created"] == 0
    assert calls == []
    assert not mn.SENT_TASKS_PATH.exists()


def test_test_phone_routes_only_to_test_target_and_does_not_pollute_sent_tasks(monkeypatch):
    calls = _install_fake_feishu_http(monkeypatch)
    sent_cards: list[str] = []

    monkeypatch.setattr(mn, "resolve_phone_to_open_id", lambda phone: "ou_tester_99")
    monkeypatch.setattr(mn, "send_card_message", lambda oid, card: sent_cards.append(oid) or {"message_id": "om_test"})
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": "rec_test", "created": True, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "set_alert_triggered", lambda rid, message_id="": None)
    monkeypatch.setattr(mn, "load_national_recipients", _sample_national)

    res = mn.notify_matches(
        [_sample_match()],
        _sample_recipients(),
        dry_run=False,
        test_phone="13800009999",
    )
    assert sent_cards == ["ou_tester_99"]
    assert res["todos_created"] == 1
    task_posts = [c for c in calls if c["method"] == "POST" and "/task/v2/tasks" in c["url"]]
    assert len(task_posts) == 1
    assert task_posts[0]["body"]["members"] == [{"id": "ou_tester_99", "type": "user", "role": "assignee"}]
    assert task_posts[0]["body"]["client_token"] == make_client_token(
        "m-hero-vip-custom-alert",
        "test:TK202612280001:ou_tester_99",
        ["ou_tester_99"],
    )
    # 关键：test_phone 模式绝不污染 sent_tasks.json
    assert not mn.SENT_TASKS_PATH.exists()


def test_due_date_fallback_priority():
    p1 = mn.build_vip_todo_payload(_sample_match(due_at="2026-12-31", next_appointment_at="2026-12-30 10:00"), role="supervisor")
    assert p1["due_at"] == "2026-12-31"

    p2 = mn.build_vip_todo_payload(_sample_match(due_at="", next_appointment_at="2026-12-30 10:00"), role="supervisor")
    assert p2["due_at"] == "2026-12-30 10:00"

    p3 = mn.build_vip_todo_payload(_sample_match(due_at="待定", next_appointment_at=""), role="admin")
    assert parse_due_ms(p3["due_at"]) is not None
    assert "区域管理员提醒" in p3["description"]


def test_web_console_callback_auto_completes_stored_todos(monkeypatch):
    calls = _install_fake_feishu_http(monkeypatch)
    marked: list[tuple[str, str]] = []
    patched_cards: list[str] = []

    mn.save_sent_tasks(
        {
            "tasks": {
                "TK202612280001": {
                    "vin": "TESTVIN0000000001",
                    "sent_at": "2026-12-28 09:00:00",
                    "recipients": ["督导甲", "全国丙"],
                    "task_guids": {
                        "ou_sup_1": "guid_sup_1",
                        "ou_nat_1": "guid_nat_1",
                    },
                    "tracking_records": {
                        "rec_sup_1": {"open_id": "ou_sup_1", "task_guid": "guid_sup_1"}
                    },
                }
            }
        }
    )

    import tracking_bitable
    import feishu_client

    monkeypatch.setattr(tracking_bitable, "mark_store_reminded", lambda rid, confirmer_open_id="": marked.append((rid, confirmer_open_id)))
    monkeypatch.setattr(feishu_client, "patch_card_message", lambda mid, card: patched_cards.append(mid))

    # 直接调用 _async_mark_store_reminded（同步测试完整闭环）
    wc._async_mark_store_reminded(
        "rec_sup_1",
        open_id="ou_sup_1",
        message_id="om_1",
        card={"header": {"title": {"tag": "plain_text", "content": "done"}}},
        task_code="TK202612280001",
    )

    assert marked == [("rec_sup_1", "ou_sup_1")]
    assert patched_cards == ["om_1"]

    patch_calls = [c for c in calls if c["method"] == "PATCH" and "/task/v2/tasks/" in c["url"]]
    patched_guids = [c["url"].split("/task/v2/tasks/")[1].split("?")[0] for c in patch_calls]
    assert patched_guids == ["guid_sup_1", "guid_nat_1"]
    assert all(c["body"]["update_fields"] == ["completed_at"] for c in patch_calls)

    # 持久化 completed_task_guids，重复回调不再重复 PATCH
    stored = mn.load_sent_tasks()["tasks"]["TK202612280001"]
    assert set(stored["completed_task_guids"]) == {"guid_sup_1", "guid_nat_1"}
    again = mn.complete_todos_for_confirmation(task_code="TK202612280001", record_id="rec_sup_1", confirmer_open_id="ou_sup_1")
    assert again["skipped"] == "no_open_todos"
    assert len([c for c in calls if c["method"] == "PATCH" and "/task/v2/tasks/" in c["url"]]) == 2


def test_complete_todos_record_id_fallback_legacy_and_permission_error(monkeypatch):
    # 1) task_code 为空时通过 record_id 反查完成
    calls = _install_fake_feishu_http(monkeypatch)
    mn.save_sent_tasks(
        {
            "tasks": {
                "TK_FALLBACK": {
                    "vin": "TESTVIN0000000002",
                    "tracking_records": {"rec_only": {"open_id": "ou_sup_2", "task_guid": "guid_only"}},
                },
                "TK_LEGACY": {
                    "vin": "TESTVIN0000000003",
                    "recipients": ["老督导"],
                },
            }
        }
    )
    res_fb = mn.complete_todos_for_confirmation(task_code="", record_id="rec_only", confirmer_open_id="ou_sup_2")
    assert res_fb["ok"] is True and res_fb["completed"] == ["guid_only"]
    assert any("guid_only" in c["url"] for c in calls if c["method"] == "PATCH")

    # 2) 旧版 sent_tasks.json 无 task_guids 字段完全兼容
    res_legacy = mn.complete_todos_for_confirmation(task_code="TK_LEGACY", record_id="", confirmer_open_id="ou_x")
    assert res_legacy["ok"] is True and res_legacy["skipped"] == "no_open_todos"

    # 3) 99991672 缺权时不抛异常，且不误标为已完成
    _install_fake_feishu_http(monkeypatch, permission_denied=True)
    mn.save_sent_tasks(
        {
            "tasks": {
                "TK_PERM": {
                    "vin": "TESTVIN0000000004",
                    "task_guids": {"ou_sup_3": "guid_perm"},
                }
            }
        }
    )
    res_perm = mn.complete_todos_for_confirmation(task_code="TK_PERM", confirmer_open_id="ou_sup_3")
    assert res_perm["ok"] is False
    assert res_perm["completed"] == []
    assert res_perm["failed"][0]["action"] == "permission_denied"
    assert "completed_task_guids" not in mn.load_sent_tasks()["tasks"]["TK_PERM"]


def test_feishu_card_callback_route_passes_task_code_to_async_worker(monkeypatch):
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(wc, "_feishu_verification_token", lambda: "")
    monkeypatch.setattr(wc, "_card_callback_should_skip", lambda _rid: False)

    def _capture_async(record_id, *, open_id, message_id, card, task_code=""):
        captured.append(
            {
                "record_id": record_id,
                "open_id": open_id,
                "message_id": message_id,
                "task_code": task_code,
            }
        )

    class _InlineThread:
        def __init__(self, target, kwargs=None, daemon=True):  # noqa: ARG002
            self._target = target
            self._kwargs = kwargs or {}

        def start(self):
            self._target(**self._kwargs)

    monkeypatch.setattr(wc, "_async_mark_store_reminded", _capture_async)
    monkeypatch.setattr(wc.threading, "Thread", _InlineThread)

    client = wc.app.test_client()
    resp = client.post(
        "/feishu/card",
        json={
            "schema": "2.0",
            "header": {"event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_sup_cb"},
                "context": {"open_message_id": "om_cb_1"},
                "action": {
                    "value": {
                        "action": "store_reminded",
                        "record_id": "rec_cb_1",
                        "task_code": "TK_CB_001",
                        "vin": "TESTVIN0000000009",
                        "name": "示例客户",
                        "store_name": "示例门店",
                        "region": "华中区",
                    }
                },
            },
        },
    )
    assert resp.status_code == 200
    assert captured == [
        {
            "record_id": "rec_cb_1",
            "open_id": "ou_sup_cb",
            "message_id": "om_cb_1",
            "task_code": "TK_CB_001",
        }
    ]
