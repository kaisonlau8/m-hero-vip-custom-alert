"""UI 文案巡检测试：确保业务页面不含内部 Playwright/Chromium/录制器/会话复用/PID 调试文案。"""

from __future__ import annotations

import sys
import types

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

import dfmc_browser_utils
import web_console


def test_browser_labels_hide_playwright_chromium():
    label = dfmc_browser_utils.browser_label("chromium")
    assert "Playwright" not in label
    assert "Chromium" not in label
    assert label == "内置浏览器"


def test_dashboard_hides_recorder_session_sharing_and_debug_fields(monkeypatch):
    monkeypatch.setattr(web_console, "_load_browser_state", lambda: {
        "pid": 23456,
        "port": 9333,
        "browserExecutable": "/tmp/Google Chrome for Testing",
        "startedAt": "2026-12-28T08:00:00",
    })
    monkeypatch.setattr(web_console, "_cdp_port_alive", lambda _p: False)
    monkeypatch.setattr(web_console, "_dms_page_alive", lambda _p: False)
    monkeypatch.setattr(web_console, "_get_keepalive_info", lambda: {
        "running": False,
        "need_login": False,
        "next_refresh_at_epoch": 0,
        "seconds_left": 0,
    })
    monkeypatch.setattr(web_console, "_get_recorder_info", lambda: {"running": False})
    monkeypatch.setattr(web_console, "_list_recordings", lambda _n=10: [])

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
        "▼",
        "▾",
    ):
        assert forbidden not in visible

    assert "VIP 保养提醒与同步任务" in visible
    assert "同步会话" in visible
    assert "VIP 客户数" in visible
