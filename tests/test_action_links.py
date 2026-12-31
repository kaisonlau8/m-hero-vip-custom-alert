"""VIP 保养提醒通知、守护告警与飞书待办直达深链接/按钮测试（全离线 Mock HTTP）。"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import directory_sync
import feishu_client as fc
import health_watchdog as hw
import match_and_notify as mn
import web_console as wc
from mhero_auth.feishu_todo import clear_permission_warning_cache, clear_token_cache


def _card_url_buttons(card: dict[str, Any]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for elem in card.get("elements") or []:
        if not isinstance(elem, dict):
            continue
        if elem.get("tag") == "action":
            for act in elem.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button" and act.get("url"):
                    label = str((act.get("text") or {}).get("content") or "")
                    found.append((label, str(act["url"])))
        elif elem.get("tag") == "button" and elem.get("url"):
            label = str((elem.get("text") or {}).get("content") or "")
            found.append((label, str(elem["url"])))
    return found


def _card_button_labels(card: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    for elem in card.get("elements") or []:
        if isinstance(elem, dict) and elem.get("tag") == "action":
            for act in elem.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button":
                    labels.append(str((act.get("text") or {}).get("content") or ""))
    return labels


def _card_button_details(card: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for elem in card.get("elements") or []:
        if isinstance(elem, dict) and elem.get("tag") == "action":
            for act in elem.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button":
                    out.append(act)
    return out


def _card_notes(card: dict[str, Any]) -> str:
    parts: list[str] = []
    for elem in card.get("elements") or []:
        if isinstance(elem, dict) and elem.get("tag") == "note":
            for sub in elem.get("elements") or []:
                if isinstance(sub, dict) and sub.get("content"):
                    parts.append(str(sub["content"]))
    return " ".join(parts)


class _FakeResp:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def test_vip_action_link_defaults_and_env_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("VIP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

    assert fc.vip_action_link() == (
        "https://sso-after-sales.m-hero.com/vip/",
        "查看 VIP 保养明细",
    )
    assert fc.vip_action_link("vip_task_matched", store_code="D001") == (
        "https://sso-after-sales.m-hero.com/vip/stores/D001",
        "查看本店 VIP 车辆",
    )

    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://staging.example.test/")
    assert fc.vip_action_link("vip_task_matched") == (
        "https://staging.example.test/vip/",
        "查看 VIP 保养明细",
    )
    assert fc.vip_action_link("vip_task_matched", store_code="D001") == (
        "https://staging.example.test/vip/stores/D001",
        "查看本店 VIP 车辆",
    )

    monkeypatch.setenv("VIP_PUBLIC_BASE_URL", "https://custom.example.test/vip")
    assert fc.vip_action_link() == (
        "https://custom.example.test/vip",
        "查看 VIP 保养明细",
    )


def test_build_vip_alert_card_includes_link_button_for_every_role_and_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("VIP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    sample = {
        "store_name": "武汉光谷示范店",
        "store_code": "D001",
        "region": "华中区",
        "vin": "TESTVIN0000888801",
        "name": "示例车主",
        "vip_level": "黑金VIP",
        "task_code": "TK20261230001",
    }

    # 1) 督导未确认卡片：保留「已提醒门店」回调按钮 + 「查看本店 VIP 车辆」+ 「前往 VIP 概览」
    c_sup = fc.build_vip_alert_card(sample, role="supervisor", tracking_record_id="rec_1")
    assert _card_button_labels(c_sup) == ["已提醒门店", "查看本店 VIP 车辆", "前往 VIP 概览"]
    assert _card_url_buttons(c_sup) == [
        ("查看本店 VIP 车辆", "https://sso-after-sales.m-hero.com/vip/stores/D001"),
        ("前往 VIP 概览", "https://sso-after-sales.m-hero.com/vip/"),
    ]
    sup_btns = _card_button_details(c_sup)
    assert [b["type"] for b in sup_btns] == ["primary", "default", "default"]
    assert all("multi_url" in b and b["multi_url"]["pc_url"] == b["url"] for b in sup_btns[1:])
    assert "猛士售后智能管理" in _card_notes(c_sup)

    # 2) 督导已确认卡片：保留「查看本店 VIP 车辆」主按钮 + 「前往 VIP 概览」次按钮
    c_sup_done = fc.build_vip_alert_card(sample, role="supervisor", tracking_record_id="rec_1", confirmed=True)
    assert _card_url_buttons(c_sup_done) == [
        ("查看本店 VIP 车辆", "https://sso-after-sales.m-hero.com/vip/stores/D001"),
        ("前往 VIP 概览", "https://sso-after-sales.m-hero.com/vip/"),
    ]
    assert [b["type"] for b in _card_button_details(c_sup_done)] == ["primary", "default"]
    assert "猛士售后智能管理" in _card_notes(c_sup_done)

    # 3) 管理员 / 全国 / 门店单店卡片：带「查看本店 VIP 车辆」(primary) + 「前往 VIP 概览」(default)
    for role in ("admin", "national", "store", ""):
        c_other = fc.build_vip_alert_card(sample, role=role)
        assert _card_url_buttons(c_other) == [
            ("查看本店 VIP 车辆", "https://sso-after-sales.m-hero.com/vip/stores/D001"),
            ("前往 VIP 概览", "https://sso-after-sales.m-hero.com/vip/"),
        ]
        assert [b["type"] for b in _card_button_details(c_other)] == ["primary", "default"]
        assert "猛士售后智能管理" in _card_notes(c_other)

    # 4) 无门店编码的汇总卡片：带「查看 VIP 保养明细」(primary)
    c_summary = fc.build_vip_alert_card({k: v for k, v in sample.items() if k != "store_code"}, role="admin")
    assert _card_url_buttons(c_summary) == [
        ("查看 VIP 保养明细", "https://sso-after-sales.m-hero.com/vip/")
    ]


def test_vip_notify_matches_watchdog_and_test_send_carry_action_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """覆盖 VIP 保养提醒、门店待办、守护异常/恢复告警与测试发送全链路 action_url/action_label。"""
    clear_token_cache()
    clear_permission_warning_cache()

    monkeypatch.delenv("VIP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://portal.example.test")
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("APP_ID", "heroclaw-proxy")
    monkeypatch.setenv("APP_SECRET", "heroclaw-proxy")
    monkeypatch.setenv("FEISHU_TODO_ENABLED", "1")

    monkeypatch.setattr(mn, "SENT_TASKS_PATH", tmp_path / "sent_tasks.json")
    monkeypatch.setattr(mn, "TODO_SETTINGS_PATH", tmp_path / "todo_settings.json")
    monkeypatch.setattr(mn, "NOTIFY_RULES_PATH", tmp_path / "no_custom_vip_rules.json")
    monkeypatch.setattr(mn.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        directory_sync,
        "load_directory",
        lambda: {
            "stores": [
                {
                    "code": "D001",
                    "name": "武汉示范店",
                    "region": "华中区",
                    "supervisor": {"name": "张督导", "open_id": "ou_sup_1"},
                    "service_managers": [{"name": "李经理", "open_id": "ou_store_1"}],
                }
            ]
        },
    )
    monkeypatch.setattr(mn, "load_directory", directory_sync.load_directory)
    monkeypatch.setattr(mn, "load_national_recipients", lambda: [])
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": "rec_vip_1", "created": True, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "set_alert_triggered", lambda rid, message_id="": None)

    sent_payloads: list[dict[str, Any]] = []
    seq = {"n": 0}

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):  # noqa: ARG001
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
            seq["n"] += 1
            return _FakeResp(
                {
                    "ok": True,
                    "notify_ok": body.get("channel") in ("notify", "both"),
                    "notify_result": {"message_id": f"om_vip_{seq['n']}"},
                    "todo_ok": body.get("channel") in ("todo", "both"),
                    "todo_result": {"ok": True, "task_guid": f"guid_vip_{seq['n']}", "action": "created"},
                }
            )
        return _FakeResp({"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    # 1) VIP 保养提醒 + 督导/门店飞书待办
    res = mn.notify_matches(
        [
            {
                "task_code": "TK20261230009",
                "vin": "TESTVIN0000888899",
                "plate": "鄂A88899",
                "store_code": "D001",
                "store_name": "武汉示范店",
                "region": "华中区",
                "name": "示例车主",
                "vip_level": "黑金VIP",
                "task_type": "首保招揽",
                "due_at": "2026-12-31",
            }
        ],
        [
            {
                "name": "张督导",
                "open_id": "ou_sup_1",
                "role": "supervisor",
                "regions": ["华中区"],
                "levels": ["黑金VIP"],
            }
        ],
        dry_run=False,
        todo_settings={"todo_for_supervisor": True, "todo_for_store": True},
    )
    assert res["sent"] == 1
    assert res["todos_created"] == 2

    notify_sends = [p for p in sent_payloads if p["channel"] == "notify"]
    todo_sends = [p for p in sent_payloads if p["channel"] == "todo"]
    assert len(notify_sends) == 1
    assert notify_sends[0]["action_url"] == "https://portal.example.test/vip/stores/D001"
    assert notify_sends[0]["action_label"] == "查看本店 VIP 车辆"
    assert notify_sends[0]["buttons"] == [
        {"label": "查看本店 VIP 车辆", "url": "https://portal.example.test/vip/stores/D001", "type": "primary"},
        {"label": "前往 VIP 概览", "url": "https://portal.example.test/vip/", "type": "default"},
    ]
    assert _card_url_buttons(notify_sends[0]["card"]) == [
        ("查看本店 VIP 车辆", "https://portal.example.test/vip/stores/D001"),
        ("前往 VIP 概览", "https://portal.example.test/vip/"),
    ]
    assert len(todo_sends) == 2
    for tp in todo_sends:
        assert tp["action_url"] == "https://portal.example.test/vip/stores/D001"
        assert tp["action_label"] == "查看本店 VIP 车辆"
        assert tp["todo"]["origin_url"] == "https://portal.example.test/vip/stores/D001"
        assert tp["todo"]["origin_title"] == "查看本店 VIP 车辆"
        assert "查看本店 VIP 车辆：https://portal.example.test/vip/stores/D001" in tp["todo"]["description"]

    # 2) 健康守护异常告警 & 恢复通知均附 /vip/ 汇总按钮与文案
    sent_payloads.clear()
    monkeypatch.setattr(hw, "STATE_PATH", tmp_path / "wd_state.json")
    monkeypatch.setattr(hw, "NOTIFY_RULES_PATH", tmp_path / "no_wd_rules.json")
    monkeypatch.setattr(hw, "resolve_alert_open_id", lambda: "ou_sup_1")

    state = {"healthy": True, "fail_streak": 1, "last_alert_at": 0}
    hw.maybe_alert(state, ok=False, detail="HTTP 502", url="http://127.0.0.1:9002/api/vip/status", cooldown_sec=60)
    hw.maybe_alert(state, ok=True, detail="ok", url="http://127.0.0.1:9002/api/vip/status", cooldown_sec=60)

    assert len(sent_payloads) == 2
    for wp in sent_payloads:
        assert wp["action_url"] == "https://portal.example.test/vip/"
        assert wp["action_label"] == "查看 VIP 保养明细"
        assert wp["buttons"] == [
            {"label": "查看 VIP 保养明细", "url": "https://portal.example.test/vip/", "type": "primary"}
        ]
        assert "查看 VIP 保养明细：https://portal.example.test/vip/" in wp["text"]

    # 3) 通知管理测试发送（/api/notifications/test）
    sent_payloads.clear()
    if wc._vip_notify_store is not None:
        monkeypatch.setattr(wc._vip_notify_store, "path", tmp_path / "vip_hc_rules.json")
    client = wc.app.test_client()
    r_test = client.post(
        "/api/notifications/test",
        json={"rule_id": "vip_maintenance_due", "dry_run": True, "test_open_id": "ou_tester"},
    )
    assert r_test.status_code == 200
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["action_url"] == "https://portal.example.test/vip/"
    assert sent_payloads[0]["action_label"] == "进入 VIP 保养提醒"
    assert _card_url_buttons(sent_payloads[0]["card"]) == [
        ("进入 VIP 保养提醒", "https://portal.example.test/vip/")
    ]


def test_vip_direct_feishu_todo_text_rule_watchdog_rule_and_card_callback_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """覆盖直连飞书 Task v2、文本模式规则、通知规则驱动守护告警与卡片回调闭环链接。"""
    clear_token_cache()
    clear_permission_warning_cache()

    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    monkeypatch.delenv("VIP_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://direct.example.test")
    monkeypatch.setenv("APP_ID", "cli_direct_vip")
    monkeypatch.setenv("APP_SECRET", "sec_direct_vip")
    monkeypatch.setenv("FEISHU_TODO_ENABLED", "1")

    monkeypatch.setattr(mn, "SENT_TASKS_PATH", tmp_path / "sent_tasks.json")
    monkeypatch.setattr(mn, "TODO_SETTINGS_PATH", tmp_path / "todo_settings.json")
    rules_path = tmp_path / "vip_rules.json"
    monkeypatch.setattr(mn, "NOTIFY_RULES_PATH", rules_path)
    monkeypatch.setattr(mn.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mn, "load_directory", lambda: {"stores": []})
    monkeypatch.setattr(mn, "load_national_recipients", lambda: [])
    monkeypatch.setattr(
        mn,
        "upsert_tracking_from_task",
        lambda item, t, dry_run=False: {"record_id": "rec_d1", "created": True, "status": "待提醒门店"},
    )
    monkeypatch.setattr(mn, "set_alert_triggered", lambda rid, message_id="": None)

    store = mn.get_vip_notify_store(rules_path)
    assert store is not None
    store.upsert_rule(
        {
            "id": "vip_maintenance_due",
            "name": "文本格式 VIP 保养提醒",
            "enabled": True,
            "trigger_type": "vip_task_matched",
            "trigger_params": {"vip_scope": "全部级别"},
            "delivery_mode": "both",
            "msg_format": "text",
            "recipient_roles": ["supervisor"],
            "title_template": "VIP 保养提醒 · {门店名称}",
            "body_template": "客户：{客户姓名}",
            "todo_summary_template": "跟进：{客户姓名}",
        }
    )

    sent_texts: list[tuple[str, str]] = []
    monkeypatch.setattr(mn, "send_text_message", lambda oid, txt: sent_texts.append((oid, txt)) or {"message_id": "om_t1"})

    task_posts: list[dict[str, Any]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 15.0):  # noqa: ARG001
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeResp({"code": 0, "tenant_access_token": "t-direct", "expire": 7200})
        if "/task/v2/tasks" in req.full_url and req.get_method().upper() == "POST":
            task_posts.append(body)
            return _FakeResp({"code": 0, "data": {"task": {"guid": f"gv_{len(task_posts)}", "url": "https://feishu/t"}}})
        raise AssertionError(f"Unexpected call: {req.get_method()} {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    res = mn.notify_matches(
        [
            {
                "task_code": "TK_DIRECT_01",
                "vin": "TESTVIN0000777701",
                "store_code": "D001",
                "store_name": "武汉示范店",
                "region": "华中区",
                "name": "示例车主",
                "vip_level": "黑金VIP",
                "due_at": "2026-12-31",
            }
        ],
        [
            {
                "name": "张督导",
                "open_id": "ou_sup_1",
                "role": "supervisor",
                "regions": ["华中区"],
                "levels": ["黑金VIP"],
            }
        ],
    )
    assert res["sent"] == 1
    assert res["todos_created"] == 1
    assert len(sent_texts) == 1
    assert "查看本店 VIP 车辆：https://direct.example.test/vip/stores/D001" in sent_texts[0][1]
    assert len(task_posts) == 1
    assert task_posts[0]["origin"]["href"] == {
        "title": "查看本店 VIP 车辆",
        "url": "https://direct.example.test/vip/stores/D001",
    }
    assert "查看本店 VIP 车辆：https://direct.example.test/vip/stores/D001" in task_posts[0]["description"]

    # 规则驱动的守护告警（dispatch_rule_to_recipients -> fallback_send_notify）也附带 /vip/ 链接
    wd_sent: list[tuple[str, str, str, str]] = []
    monkeypatch.setattr(hw, "STATE_PATH", tmp_path / "wd_rule_state.json")
    monkeypatch.setattr(hw, "NOTIFY_RULES_PATH", rules_path)
    monkeypatch.setattr(hw, "resolve_alert_open_id", lambda: "ou_sup_1")
    monkeypatch.setattr(
        hw,
        "send_text_message",
        lambda oid, txt, **kw: wd_sent.append((oid, txt, kw.get("action_url", ""), kw.get("action_label", "")))
        or {"message_id": "om_wd"},
    )
    hw.maybe_alert(
        {"healthy": True, "fail_streak": 1, "last_alert_at": 0},
        ok=False,
        detail="timeout",
        url="http://127.0.0.1:9002/api/vip/status",
        cooldown_sec=60,
    )
    assert len(wd_sent) == 1
    assert wd_sent[0][2] == "https://direct.example.test/vip/"
    assert wd_sent[0][3] == "查看 VIP 保养明细"
    assert "查看 VIP 保养明细：https://direct.example.test/vip/" in wd_sent[0][1]

    # /feishu/card 回调返回已确认卡片也带单店直达按钮（无 store_code 时退化为「查看 VIP 保养明细」）
    monkeypatch.setattr(wc, "_feishu_verification_token", lambda: "")
    monkeypatch.setattr(wc, "_card_callback_should_skip", lambda _rid: True)
    cb_resp = wc.app.test_client().post(
        "/feishu/card",
        json={
            "schema": "2.0",
            "header": {"event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_sup_1"},
                "context": {"open_message_id": "om_cb_1"},
                "action": {
                    "value": {
                        "action": "store_reminded",
                        "record_id": "rec_cb_1",
                        "task_code": "TK_DIRECT_01",
                        "vin": "TESTVIN0000777701",
                        "name": "示例车主",
                        "store_code": "D001",
                        "store_name": "武汉示范店",
                        "region": "华中区",
                    }
                },
            },
        },
    )
    assert cb_resp.status_code == 200
    cb_card = cb_resp.get_json()["card"]["data"]
    assert _card_url_buttons(cb_card) == [
        ("查看本店 VIP 车辆", "https://direct.example.test/vip/stores/D001"),
        ("前往 VIP 概览", "https://direct.example.test/vip/"),
    ]

