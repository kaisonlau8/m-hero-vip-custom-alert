"""验证 VIP 系统从 DMS 数据中台读取保养提醒任务并支持触发远端刷新。"""

from __future__ import annotations

import json
from pathlib import Path

import dms_client
import pipeline


def test_vip_fetches_reminders_from_dms_hub_dir_and_runs_pipeline(tmp_path: Path, monkeypatch):
    hub_dir = tmp_path / "dms_hub"
    hub_dir.mkdir()
    now_str = dms_client.beijing_now().strftime("%Y-%m-%d %H:%M:%S")
    (hub_dir / "maintenance_reminders.json").write_text(
        json.dumps(
            {
                "dataset": "maintenance_reminders",
                "synced_at": now_str,
                "snapshot_date": now_str[:10],
                "source_file": "保养提醒任务列表.xlsx",
                "record_count": 2,
                "records": [
                    {
                        "vin": "LDP91700000000001",
                        "task_code": "TK001",
                        "task_type": "首保提醒",
                        "created_at": "2026-12-28 08:00:00",
                        "store_code": "MSCHUB002",
                        "store_name": "武汉光谷店",
                        "region": "华中区",
                    },
                    {
                        "vin": "LDP91700000000002",
                        "task_code": "TK002",
                        "task_type": "定保提醒",
                        "created_at": "2026-12-28 09:00:00",
                        "store_code": "MSCSCS001",
                        "store_name": "成都店",
                        "region": "西南区",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    dms_client._CACHE.update({"sig": None, "payload": None})

    captured = {}

    def fake_match_and_notify(xlsx_path=None, *, tasks=None, source_label="", dry_run=False, test_phone=None):
        captured["tasks"] = tasks
        captured["source_label"] = source_label
        captured["dry_run"] = dry_run
        return {"matched": 1, "sent": 0, "task_count": len(tasks or [])}

    monkeypatch.setattr(pipeline, "run_match_and_notify", fake_match_and_notify)
    monkeypatch.setattr(pipeline, "MANIFEST_PATH", tmp_path / "run_manifest.json")

    res = pipeline.run_pipeline(dry_run=True)
    assert res["ok"] is True
    assert res["dms_data"]["source"] == "dms_hub"
    assert res["dms_data"]["record_count"] == 2
    assert len(captured["tasks"]) == 2
    assert captured["tasks"][0]["task_code"] == "TK001"
    assert captured["dry_run"] is True


def test_vip_requests_remote_hub_sync_when_stale_or_forced(tmp_path: Path, monkeypatch):
    hub_dir = tmp_path / "dms_hub"
    hub_dir.mkdir()
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    monkeypatch.setenv("MHERO_DMS_URL", "http://127.0.0.1:9003")
    monkeypatch.setenv("MHERO_DMS_TOKEN", "test-dms-service-token-123456")
    dms_client._CACHE.update({"sig": None, "payload": None})

    sync_calls = []

    def fake_post(path: str, body: dict, *, timeout: float = 600.0):
        sync_calls.append((path, body))
        now_str = dms_client.beijing_now().strftime("%Y-%m-%d %H:%M:%S")
        (hub_dir / "maintenance_reminders.json").write_text(
            json.dumps(
                {
                    "dataset": "maintenance_reminders",
                    "synced_at": now_str,
                    "snapshot_date": now_str[:10],
                    "record_count": 1,
                    "records": [{"vin": "VIN1", "task_code": "TK9", "task_type": "首保", "created_at": now_str}],
                }
            ),
            encoding="utf-8",
        )
        return {"ok": True, "dataset": "maintenance_reminders"}

    monkeypatch.setattr(dms_client, "_http_post_json", fake_post)
    payload = dms_client.fetch_maintenance_reminders(force_refresh=True)
    assert len(sync_calls) == 1
    assert sync_calls[0][0] == "/api/v1/sync"
    assert sync_calls[0][1]["dataset"] == "maintenance_reminders"
    assert sync_calls[0][1]["wait"] is True
    assert len(payload["records"]) == 1


def test_vip_raises_on_sync_failure_instead_of_silently_reusing_stale_snapshot(tmp_path: Path, monkeypatch):
    from datetime import timedelta
    import pytest

    hub_dir = tmp_path / "dms_hub_stale"
    hub_dir.mkdir()
    stale_str = (dms_client.beijing_now() - timedelta(hours=26)).strftime("%Y-%m-%d %H:%M:%S")
    (hub_dir / "maintenance_reminders.json").write_text(
        json.dumps(
            {
                "dataset": "maintenance_reminders",
                "synced_at": stale_str,
                "snapshot_date": stale_str[:10],
                "record_count": 1,
                "records": [{"vin": "VIN_OLD", "task_code": "TK_OLD", "task_type": "首保", "created_at": stale_str}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    dms_client._CACHE.update({"sig": None, "payload": None})

    def failing_post(path: str, body: dict, *, timeout: float = 600.0):
        raise RuntimeError("保养提醒数据更新失败（HTTP 502）：会话需重新登录")

    monkeypatch.setattr(dms_client, "_http_post_json", failing_post)

    # 需要新鲜数据（max_age_minutes=360）而同步失败时，必须显式报错，绝不静默拿昨日旧数据发提醒
    with pytest.raises(RuntimeError, match="保养提醒数据更新失败"):
        dms_client.fetch_maintenance_reminders(force_refresh=False, max_age_minutes=360.0)

    # 显式使用当前数据（skip_crawl -> max_age_minutes=0）时，不请求同步，直接读取当前快照
    cur = dms_client.fetch_maintenance_reminders(force_refresh=False, max_age_minutes=0.0)
    assert cur["records"][0]["task_code"] == "TK_OLD"


def test_vip_http_only_mode_reads_fresh_dataset_without_blocking_on_sync(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(tmp_path / "unmounted_dir"))
    dms_client._CACHE.update({"sig": None, "payload": None})
    now_str = dms_client.beijing_now().strftime("%Y-%m-%d %H:%M:%S")

    monkeypatch.setattr(
        dms_client,
        "_http_get_json",
        lambda path, *, timeout=10.0: {
            "ok": True,
            "dataset": "maintenance_reminders",
            "synced_at": now_str,
            "records": [{"vin": "VIN_HTTP", "task_code": "TK_HTTP", "task_type": "首保", "created_at": now_str}],
        },
    )
    monkeypatch.setattr(
        dms_client,
        "_http_post_json",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("fresh HTTP dataset must not trigger POST /api/v1/sync")),
    )

    out = dms_client.fetch_maintenance_reminders(force_refresh=False, max_age_minutes=360.0)
    assert out["records"][0]["task_code"] == "TK_HTTP"

