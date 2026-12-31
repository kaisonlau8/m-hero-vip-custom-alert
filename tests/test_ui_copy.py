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
        "猛士服务运营",
        "btn-vip-sync",
        "btn-vip-crawl",
        "btn-vip-pipeline",
        "btn-vip-dry",
        "btn-sched-start",
        "btn-sched-stop",
        "vipSync(",
        "vipCrawl(",
        "vipPipeline(",
        "schedStart(",
        "schedStop(",
        "更新保养数据",
        "使用当前数据试算",
        "启动定时等候",
        "停止定时",
        "<button",
        "▼",
        "▾",
    ):
        assert forbidden not in visible

    assert "VIP 保养提醒" in visible
    assert "自动运行状态" in visible
    assert "保养数据状态" in visible
    assert "保养任务数" in visible
    assert "VIP 客户数" in visible
    assert "猛士售后智能管理" in html
    assert "window.MheroFeedback" in html
    for forbidden_sym in ("→", "⚠️", "🚨", "🔴"):
        assert forbidden_sym not in visible

    # 全部手动触发 / 手动同步接口均已下线（后台定时自动调度保持运行）
    for removed_ep in (
        "/contacts/sync",
        "/api/vip/sync",
        "/api/vip/crawl",
        "/api/vip/pipeline",
        "/api/vip/scheduler/start",
        "/api/vip/scheduler/stop",
    ):
        assert client.post(removed_ep, json={}).status_code == 404

    contacts_html = client.get("/contacts").get_data(as_text=True)
    contacts_visible = contacts_html.split("<body", 1)[1].split("<script>", 1)[0]
    for forbidden in (
        "▼", "▾", "→", "⚠️", "🚨", "🔴", "Playwright", "Chromium", "SQLite", "JSON",
        "vip-todo-settings-form", 'action="/contacts/todo-settings"',
        'action="/contacts/sync"', "立即同步", "从「猛士联络人」同步", "猛士服务运营",
        "系统自动同步", "全国收件人", "btn-vip-nat-add", "vip-nat-modal", "<form", "<button",
        "<th>手机号</th>", "不选客户级别则接收全部级别", "适用客户级别、飞书通知", "onsubmit=\"return confirm",
    ):
        assert forbidden not in contacts_visible
    assert "前往通知管理" in contacts_visible
    assert 'href="/notifications"' in contacts_visible
    assert "前往猛士联络人维护" in contacts_visible
    assert 'href="https://sso-after-sales.m-hero.com/contacts/"' in contacts_visible

    for method in ("post", "put", "patch", "delete"):
        resp = getattr(client, method)("/api/contacts/store", json={"code": "D001", "manager_name": "测试"})
        assert resp.status_code == 403
        assert "猛士联络人" in resp.get_json()["error"]

    # 操作反馈横幅采用零占位浮层 Toast，不挤压正文流
    contacts_msg_html = client.get("/contacts?sync_ok=1&sync_msg=已保存全国收件人").get_data(as_text=True)
    assert "ant-alert-toast-auto" in contacts_msg_html
    assert "data-ds-toast-auto" in contacts_msg_html

    base_html = (web_console.PLUGIN_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
    ds_css = (web_console.PLUGIN_ROOT / "ds" / "antd-lite.css").read_text(encoding="utf-8")
    assert ".ant-alert-toast-auto" in ds_css
    assert "猛士售后智能管理" in base_html
    assert "猛士服务运营" not in base_html
    assert "ds_feedback_css()" not in base_html
    assert "--ds-page-max: 1360px;" in ds_css
    assert "--ds-page-pad: 24px;" in ds_css
    assert "--ant-header-height: 56px;" in ds_css
    assert '<nav class="ds-nav" aria-label="主导航">' in base_html
    assert "max-width: 960px" not in base_html
    assert "max-width: 1080px" not in base_html
    assert "max-width: 1280px" not in base_html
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

    import re as _re

    client = web_console.app.test_client()
    r = client.get("/notifications")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    visible = _re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", html.split("<body", 1)[1], flags=_re.S | _re.I)
    assert "通知管理" in visible
    assert "VIP 客户保养招揽跟进提醒" in html
    assert "收件目录" in visible
    assert 'id="hc-extra-top-slot"' in html
    assert html.count('id="vip-contacts-linkage-card"') == 1
    assert html.count('id="vip-national-card"') == 1
    assert "查看门店联系人" in visible
    assert "全国收件人" in visible
    assert "全国总" in visible
    assert "S级" in visible
    assert 'id="btn-vip-nat-add"' in html
    assert 'id="vip-nat-modal"' in html
    for forbidden in ("▼", "▾", "→", "SQLite", "JSON", "open_id", "（系统自动同步）", "138****0001"):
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


def test_vip_national_recipients_crud_and_heroclaw_recipient_names(tmp_path, monkeypatch):
    """验证 VIP 全国收件人 CRUD（无手机号展示、按姓名目录直选/编辑/删除）及健康告警真实姓名透传。"""
    import directory_sync
    import health_watchdog as hw

    monkeypatch.setattr(directory_sync, "NATIONAL_PATH", tmp_path / "national_recipients.json")
    monkeypatch.setattr(
        directory_sync,
        "load_directory",
        lambda: {
            "stores": [
                {
                    "code": "D001",
                    "name": "武汉光谷用户中心",
                    "region": "华中区",
                    "supervisor": {"name": "张督导", "phone": "13800000009", "open_id": "ou_sup_01"},
                    "service_manager": {"name": "李经理", "phone": "13800000001", "open_id": "ou_mgr_01"},
                    "service_managers": [{"name": "李经理", "phone": "13800000001", "open_id": "ou_mgr_01"}],
                }
            ]
        },
    )
    monkeypatch.setattr(directory_sync, "resolve_phone_to_open_id", lambda ph: f"ou_ext_{ph[-4:]}")

    client = web_console.app.test_client()

    r0 = client.get("/api/contacts/national")
    assert r0.status_code == 200
    d0 = r0.get_json()
    assert d0["ok"] is True
    assert any(s["name"] == "张督导" and s["open_id"] == "ou_sup_01" for s in d0["staff_options"])
    assert all("phone" not in s for s in d0["staff_options"])

    # 从目录按姓名 + open_id 直选添加（S级）
    r_add = client.post(
        "/api/contacts/national",
        json={"name": "张督导", "open_id": "ou_sup_01", "levels": ["S级"]},
    )
    assert r_add.status_code == 200
    items1 = r_add.get_json()["items"]
    assert len(items1) == 1
    assert items1[0]["name"] == "张督导"
    assert items1[0]["levels"] == ["S级"]
    assert "phone" not in items1[0]

    # 新增外部人员并编辑客户级别与姓名，确认页面不泄露手机号
    assert client.post("/api/contacts/national", json={"name": "周总", "phone": "13900005678", "levels": ["S级", "A级"]}).status_code == 200
    r_ed = client.post(
        "/api/contacts/national",
        json={"orig_name": "周总", "name": "周总（全国）", "levels": ["S级"]},
    )
    assert r_ed.status_code == 200
    edited = next(x for x in r_ed.get_json()["items"] if x["name"] == "周总（全国）")
    assert edited["levels"] == ["S级"]

    notif_html = client.get("/notifications").get_data(as_text=True)
    assert "周总（全国）" in notif_html
    assert "13900005678" not in notif_html
    assert "139****5678" not in notif_html
    contacts_html = client.get("/contacts").get_data(as_text=True)
    assert "全国收件人" not in contacts_html
    assert "13900005678" not in contacts_html

    # 删除
    r_del = client.post("/api/contacts/national/delete", json={"name": "周总（全国）"})
    assert r_del.status_code == 200
    assert [x["name"] for x in r_del.get_json()["items"]] == ["张督导"]

    # 姓名反查（按 open_id、手机号、唯一脱敏号），严禁返回手机号
    assert directory_sync.resolve_person_name(open_id="ou_mgr_01") == "李经理"
    assert directory_sync.resolve_person_name(phone="13800000001") == "李经理"
    assert directory_sync.resolve_person_name(phone="138****0001") == "李经理"
    assert directory_sync.resolve_person_name(phone="13700009999") == ""

    # 健康守护告警必传真实 recipient_name（非空/非通用占位）
    sent_ctx = []
    monkeypatch.setattr(hw, "STATE_PATH", tmp_path / "wd_state.json")
    monkeypatch.setattr(hw, "NOTIFY_RULES_PATH", tmp_path / "no_wd_rules.json")
    monkeypatch.setattr(hw, "resolve_alert_open_id", lambda: "ou_sup_01")
    import feishu_client as _vfc

    def _capture_text(oid, text):
        sent_ctx.append((oid, dict(_vfc._ctx_meta()), text))
        return {"message_id": "om_wd_1"}

    monkeypatch.setattr(hw, "send_text_message", _capture_text)
    hw.maybe_alert({"healthy": True, "fail_streak": 1, "last_alert_at": 0}, ok=False, detail="timeout", url="http://127.0.0.1:9002/api/vip/status", cooldown_sec=60)
    assert len(sent_ctx) == 1
    assert sent_ctx[0][1]["recipient_name"] == "张督导"
    assert sent_ctx[0][1]["recipient_role"] == "admin"
