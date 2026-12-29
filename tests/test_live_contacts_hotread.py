"""验证 VIP 系统在配置 MHERO_CONTACTS_EXPORT_PATH 时按 mtime 实时热读最新门店目录。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import directory_sync  # noqa: E402


def test_vip_load_directory_hot_reads_shared_contacts_export(tmp_path: Path, monkeypatch):
    c_file = tmp_path / "store_directory.json"
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:00:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800000001", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "13800000002", "open_id": "ou_mgr1"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(c_file))
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    directory_sync._LIVE_DIR_CACHE.update({"sig": None, "data": None})

    d1 = directory_sync.load_directory()
    assert len(d1["stores"]) == 1
    assert d1["stores"][0]["code"] == "MSCHUB002"

    time.sleep(0.02)
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:02:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800000001", "open_id": "ou_sup1"},
                        "service_managers": [{"name": "李经理", "phone": "13800000002", "open_id": "ou_mgr1"}],
                    },
                    {
                        "code": "MSCSCS099",
                        "name": "猛士汽车成都新开用户中心",
                        "region": "西南区",
                        "status": "active",
                        "supervisor": {"name": "王督导", "phone": "13800000003", "open_id": "ou_sup2"},
                        "service_managers": [{"name": "赵经理", "phone": "13800000004", "open_id": "ou_mgr2"}],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    d2 = directory_sync.load_directory()
    assert {s["code"] for s in d2["stores"]} == {"MSCHUB002", "MSCSCS099"}
    assert "西南区" in d2["regions"]
