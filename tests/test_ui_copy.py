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
    for forbidden in ("▼", "▾", "→", "⚠️", "🚨", "🔴", "Playwright", "Chromium", "SQLite", "JSON"):
        assert forbidden not in contacts_visible

    base_html = (web_console.PLUGIN_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    assert ".vip-nav { display: flex; gap: var(--ant-space-1); flex: 0 1 auto; min-width: 0; }" in base_html
    assert 'href="/notifications"' in base_html


def test_vip_notifications_management_page_and_api(tmp_path, monkeypatch):
    if web_console._vip_notify_store is not None:
        monkeypatch.setattr(web_console._vip_notify_store, "path", tmp_path / "vip_notify_rules.json")
    client = web_console.app.test_client()
    r = client.get("/notifications")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "通知管理" in html
    assert "VIP 客户保养招揽跟进提醒" in html
    assert "▼" not in html and "▾" not in html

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
    assert save_r.get_json()["ok"] is True
