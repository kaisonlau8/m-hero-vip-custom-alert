"""UI 文案与中台化巡检测试：确保业务页面不含本地 DMS 浏览器/保活/录制器及内部技术词。"""

from __future__ import annotations

import web_console


def test_dashboard_uses_clean_business_copy_without_dms_browser_controls(monkeypatch):
    monkeypatch.setattr(
        web_console,
        "get_hub_status",
        lambda: {
            "online": True,
            "ready": True,
            "synced_at": "2026-12-29 08:30:10",
            "snapshot_date": "2026-12-29",
            "record_count": 128,
        },
    )

    client = web_console.app.test_client()
    html = client.get("/").get_data(as_text=True)
    visible = html.split("<body", 1)[1].split("<script>", 1)[0]

    for forbidden in (
        "Playwright",
        "Chromium",
        "Google Chrome for Testing",
        "浏览器录制器",
        "浏览器录制",
        "maintenance-reminder",
        "会话复用",
        "共享会话",
        "独立会话",
        "进程编号",
        "连接端口",
        "浏览器属性",
        "启动登录",
        "断开连接",
        "DMS 保活",
        "DMS 登录监控",
        "爬虫",
        "爬取",
        "JSON",
        "SQLite",
        "（系统自动同步）",
        "▼",
        "▾",
    ):
        assert forbidden not in visible

    assert "VIP 保养提醒" in visible
    assert "保养数据状态" in visible
    assert "保养任务数" in visible
    assert "VIP 客户数" in visible
    assert 'href="#i-eye"' in visible
    for forbidden_sym in ("→", "⚠️", "🚨", "🔴"):
        assert forbidden_sym not in visible

    contacts_html = client.get("/contacts").get_data(as_text=True)
    contacts_visible = contacts_html.split("<body", 1)[1].split("<script>", 1)[0]
    for forbidden in ("▼", "▾", "→", "⚠️", "🚨", "🔴", "Playwright", "Chromium", "SQLite", "JSON", "vip-todo-settings-form", 'action="/contacts/todo-settings"'):
        assert forbidden not in contacts_visible
    assert "前往通知管理" in contacts_visible
    assert 'href="/notifications"' in contacts_visible

    base_html = (web_console.PLUGIN_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    assert ".vip-nav { display: flex; gap: var(--ant-space-1); flex: 0 1 auto; min-width: 0; }" in base_html
    assert 'href="/notifications"' in base_html


def test_vip_notifications_management_page_and_api(tmp_path, monkeypatch):
    import directory_sync
    import match_and_notify as mn

    rules_file = tmp_path / "vip_notify_rules.json"
    monkeypatch.setattr(mn, "NOTIFY_RULES_PATH", rules_file)
    monkeypatch.setattr(mn, "TODO_SETTINGS_PATH", tmp_path / "todo_settings.json")
    if web_console._vip_notify_store is not None:
        monkeypatch.setattr(web_console._vip_notify_store, "path", rules_file)
    monkeypatch.setattr(directory_sync, "load_directory", lambda: {"stores": [{"code": "D001", "name": "武汉示范店"}]})
    monkeypatch.setattr(
        directory_sync,
        "national_rows_for_page",
        lambda: [{"name": "全国总", "phone": "138****0001", "levels": ["S级"], "resolved": True}],
    )

    client = web_console.app.test_client()
    r = client.get("/notifications")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    visible = html.split("<body", 1)[1].split("<script>", 1)[0]
    assert "通知管理" in visible
    assert "VIP 客户保养招揽跟进提醒" in visible
    assert "收件目录与执行节奏" in visible
    assert 'id="hc-extra-top-slot"' in html
    assert html.count('id="vip-contacts-linkage-card"') == 1
    assert "管理门店联系人与全国收件人" in visible
    assert "全国总（S级）" in visible
    for forbidden in ("▼", "▾", "→", "SQLite", "JSON", "open_id", "（系统自动同步）"):
        assert forbidden not in visible

    # 验证共享占位符校验与安全测试发送防群发拦截
    assert (
        client.post(
            "/api/notifications/rules",
            json={
                "id": "vip_maintenance_due",
                "name": "非法占位符",
                "trigger_type": "vip_task_matched",
                "delivery_mode": "notify",
                "recipient_roles": ["supervisor"],
                "title_template": "VIP {未知占位符}",
                "body_template": "门店：{门店名称}",
            },
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/notifications/test",
            json={"rule_id": "vip_maintenance_due", "dry_run": False, "test_phone": ""},
        ).status_code
        == 400
    )

    save_r = client.post(
        "/api/notifications/rules",
        json={
            "name": "铂金客户专项待办",
            "trigger_type": "vip_task_matched",
            "delivery_mode": "both",
            "recipient_roles": ["supervisor", "store"],
            "title_template": "铂金保养提醒：{客户姓名}",
            "body_template": "门店：{门店名称}",
            "todo_summary_template": "跟进铂金客户：{客户姓名}",
        },
    )
    assert save_r.status_code == 200
    save_json = save_r.get_json()
    assert save_json["ok"] is True
    assert isinstance(save_json.get("audit"), list) and len(save_json["audit"]) >= 1
