"""VIP 保养提醒一键流水线：同步名单（可选）→ 从 DMS 数据中台获取保养任务 → 匹配发送。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from bitable_sync import sync_all  # noqa: E402
from dms_client import fetch_maintenance_reminders  # noqa: E402
from import_excel import find_latest_download  # noqa: E402
from match_and_notify import run_match_and_notify  # noqa: E402
from time_utils import beijing_strftime, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

MANIFEST_PATH = PLUGIN_ROOT / "data" / "run_manifest.json"


def run_pipeline(
    *,
    skip_crawl: bool = False,
    force_refresh: bool = False,
    import_xlsx: str | None = None,
    sync_first: bool = False,
    dry_run: bool = False,
    test_phone: str | None = None,
) -> dict:
    steps: dict = {"started_at": beijing_strftime("%Y-%m-%d %H:%M:%S")}

    if sync_first:
        steps["sync"] = sync_all()
        from directory_sync import sync_directory

        try:
            steps["directory"] = sync_directory()
        except Exception as exc:
            steps["directory_error"] = str(exc)

    if import_xlsx:
        xlsx_path = Path(import_xlsx).expanduser().resolve()
        steps["dms_data"] = {"status": "import_xlsx", "file": str(xlsx_path)}
        notify = run_match_and_notify(
            xlsx_path, dry_run=dry_run, test_phone=test_phone
        )
    else:
        try:
            payload = fetch_maintenance_reminders(
                force_refresh=bool(force_refresh and not skip_crawl),
                max_age_minutes=(0.0 if skip_crawl else 360.0),
            )
            records = list(payload.get("records") or [])
            synced_at = str(payload.get("synced_at") or "")
            source_file = str(payload.get("source_file") or "maintenance_reminders")
            steps["dms_data"] = {
                "status": "ok",
                "source": "dms_hub",
                "synced_at": synced_at,
                "record_count": len(records),
                "source_file": source_file,
            }
            notify = run_match_and_notify(
                None,
                tasks=records,
                source_label=f"{source_file} ({synced_at})" if synced_at else source_file,
                dry_run=dry_run,
                test_phone=test_phone,
            )
        except Exception as hub_exc:
            if not skip_crawl:
                raise
            # 仅在显式使用本地最新数据且中台尚未初始化时兼容历史 download/*.xlsx
            fallback_xlsx = find_latest_download(PLUGIN_ROOT / "download")
            if not fallback_xlsx:
                raise RuntimeError(f"无法获取保养提醒数据：{hub_exc}") from hub_exc
            steps["dms_data"] = {"status": "local_fallback", "file": str(fallback_xlsx)}
            notify = run_match_and_notify(
                fallback_xlsx, dry_run=dry_run, test_phone=test_phone
            )

    steps["notify"] = notify
    steps["finished_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
    steps["ok"] = True

    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(
        json.dumps(steps, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(steps, ensure_ascii=False, indent=2))
    return steps


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-crawl", action="store_true", help="直接使用当前最新数据，不请求重新同步")
    parser.add_argument("--force-refresh", action="store_true", help="强制请求数据中台刷新一次 DMS 保养提醒数据")
    parser.add_argument("--import-xlsx", default="")
    parser.add_argument("--sync-first", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--test-phone", default="")
    args = parser.parse_args()
    try:
        run_pipeline(
            skip_crawl=args.skip_crawl,
            force_refresh=args.force_refresh,
            import_xlsx=args.import_xlsx or None,
            sync_first=args.sync_first,
            dry_run=args.dry_run,
            test_phone=args.test_phone or None,
        )
        return 0
    except Exception as exc:
        print(f"[ERROR] {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
