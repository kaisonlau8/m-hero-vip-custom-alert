"""VIP VIN 匹配 + 按区域/级别路由提醒人 + 角色分卡 + 任务编码去重。"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from bitable_sync import load_recipients_list, load_vip_cache  # noqa: E402
from directory_sync import load_national_recipients, national_level_matches  # noqa: E402
from feishu_client import (  # noqa: E402
    build_vip_alert_card,
    resolve_phone_to_open_id,
    send_card_message,
)
from import_excel import import_maintenance_reminder_xlsx  # noqa: E402
from time_utils import beijing_strftime, ensure_beijing_tz  # noqa: E402
from tracking_bitable import (  # noqa: E402
    STATUS_DONE,
    is_supervisor_role,
    set_alert_triggered,
    upsert_tracking_from_task,
)

ensure_beijing_tz()

SENT_TASKS_PATH = PLUGIN_ROOT / "data" / "sent_tasks.json"
_SENT_TASKS_LOCK = threading.Lock()


def load_sent_tasks() -> dict[str, Any]:
    if not SENT_TASKS_PATH.exists():
        return {"tasks": {}}
    with open(SENT_TASKS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    if "tasks" not in data:
        data = {"tasks": data if isinstance(data, dict) else {}}
    return data


def save_sent_tasks(data: dict[str, Any]) -> None:
    SENT_TASKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SENT_TASKS_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(SENT_TASKS_PATH)


def _build_todo_client(*, dry_run: bool = False) -> Any:
    """优雅加载共享 FeishuTodoClient；缺模块或缺凭证时返回 None，永不阻断主流程。"""
    try:
        from mhero_auth.feishu_todo import from_env
    except ImportError:
        return None
    try:
        return from_env(dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        print(f"[todo] 初始化客户端失败（已忽略）: {exc}")
        return None


def _todo_origin_url() -> str:
    return (
        os.getenv("VIP_PUBLIC_BASE_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or ""
    ).strip()


def _resolve_todo_due_at(item: dict[str, Any]) -> str:
    """优先取 due_at / next_appointment_at，均为空或不可解析时回退为今日日期（18:00 CST）。"""
    parse_due_ms = None
    try:
        from mhero_auth.feishu_todo import parse_due_ms as _parse_due_ms

        parse_due_ms = _parse_due_ms
    except ImportError:
        parse_due_ms = None

    for key in ("due_at", "next_appointment_at"):
        raw = str(item.get(key) or "").strip()
        if not raw:
            continue
        if parse_due_ms is None or parse_due_ms(raw):
            return raw
    return beijing_strftime("%Y-%m-%d")


def build_vip_todo_payload(item: dict[str, Any], *, role: str) -> dict[str, str]:
    """构建飞书 Todo 标题、详情与截止时间。"""
    customer_name = str(
        item.get("name")
        or item.get("owner_name")
        or item.get("driver_name")
        or item.get("vin")
        or ""
    ).strip()
    vip_level = str(item.get("vip_level") or "").strip()
    store_name = str(item.get("store_name") or "").strip()
    meta_parts = [p for p in (vip_level, store_name) if p]
    meta = f"（{' · '.join(meta_parts)}）" if meta_parts else ""
    summary = f"VIP 保养提醒：{customer_name}{meta}" if customer_name else f"VIP 保养提醒{meta}"

    fields = (
        ("客户姓名", "name"),
        ("VIP 级别", "vip_level"),
        ("VIP 属性", "vip_attrs"),
        ("客户类别", "customer_category"),
        ("门店名称", "store_name"),
        ("门店编码", "store_code"),
        ("区域", "region"),
        ("VIN", "vin"),
        ("车牌号", "plate"),
        ("车系", "series"),
        ("售后车系", "aftersales_series"),
        ("任务类型", "task_type"),
        ("任务状态", "task_status"),
        ("用车人", "driver_name"),
        ("车主", "owner_name"),
        ("下次预约时间", "next_appointment_at"),
        ("到期日期", "due_at"),
        ("任务编码", "task_code"),
    )
    lines = [
        f"{label}：{item.get(key)}"
        for label, key in fields
        if item.get(key) not in (None, "")
    ]
    if role == "supervisor":
        lines.append("操作指引：请电话提醒门店跟进，完成后在飞书卡片点击「已提醒门店」完成闭环。")
    elif role == "national":
        lines.append("角色说明：全国抄送提醒，同步知晓与督办。")
    else:
        lines.append("角色说明：区域管理员提醒。")

    return {
        "summary": summary,
        "description": "\n".join(lines),
        "due_at": _resolve_todo_due_at(item),
    }


def _upsert_vip_todo(
    todo_client: Any,
    item: dict[str, Any],
    *,
    open_id: str,
    role: str,
    existing_task_guid: str = "",
    test_mode: bool = False,
) -> Any:
    """为单个收件人创建或更新飞书 Todo；任何异常均捕获不阻断 IM 发送。"""
    if todo_client is None or not open_id:
        return None
    code = str(item.get("task_code") or "").strip()
    payload = build_vip_todo_payload(item, role=role)
    dedup_key = f"test:{code}:{open_id}" if test_mode else f"{code}:{open_id}"
    try:
        res = todo_client.upsert_todo(
            existing_task_guid,
            summary=payload["summary"],
            assignee_open_ids=[open_id],
            description=payload["description"],
            due_at=payload["due_at"],
            origin_name="VIP 保养提醒",
            origin_url=_todo_origin_url(),
            system="m-hero-vip-custom-alert",
            dedup_key=dedup_key,
        )
        if res and not res.ok and res.action not in ("disabled", "skipped", "dry_run"):
            print(
                f"[todo-warn] {code} → {open_id} action={res.action} "
                f"perm_missing={res.permission_missing} err={res.error}"
            )
        return res
    except Exception as exc:  # noqa: BLE001
        print(f"[todo-fail] {code} → {open_id}: {exc}")
        return None


def complete_todos_for_confirmation(
    *,
    task_code: str = "",
    record_id: str = "",
    confirmer_open_id: str = "",
    todo_client: Any = None,
) -> dict[str, Any]:
    """督导点击「已提醒门店」后，关闭 sent_tasks.json 中该任务对应的飞书 Todo（非阻塞）。"""
    clean_code = str(task_code or "").strip()
    clean_rec = str(record_id or "").strip()
    clean_oid = str(confirmer_open_id or "").strip()
    summary: dict[str, Any] = {
        "ok": True,
        "task_code": clean_code,
        "record_id": clean_rec,
        "completed": [],
        "failed": [],
        "skipped": "",
    }
    if not clean_code and not clean_rec:
        summary["skipped"] = "missing_key"
        return summary

    with _SENT_TASKS_LOCK:
        sent_store = load_sent_tasks()
        tasks = sent_store.setdefault("tasks", {})
        matched_code = clean_code if (clean_code and clean_code in tasks) else ""
        if not matched_code and clean_rec:
            for code_key, entry in tasks.items():
                if not isinstance(entry, dict):
                    continue
                recs = entry.get("tracking_records") or {}
                if isinstance(recs, dict) and clean_rec in recs:
                    matched_code = code_key
                    break
        if not matched_code:
            summary["skipped"] = "task_not_found"
            return summary

        entry = tasks.get(matched_code)
        if not isinstance(entry, dict):
            summary["skipped"] = "invalid_entry"
            return summary

        done_set = {
            str(g).strip()
            for g in (entry.get("completed_task_guids") or [])
            if str(g).strip()
        }
        guids_to_close: list[str] = []

        def _add_guid(val: Any) -> None:
            g = str(val or "").strip()
            if g and g not in done_set and g not in guids_to_close:
                guids_to_close.append(g)

        recs = entry.get("tracking_records") or {}
        if isinstance(recs, dict) and clean_rec and clean_rec in recs:
            rec_info = recs[clean_rec]
            if isinstance(rec_info, dict):
                _add_guid(rec_info.get("task_guid"))
            elif isinstance(rec_info, str):
                _add_guid(rec_info)

        task_guids = entry.get("task_guids") or {}
        if isinstance(task_guids, dict):
            if clean_oid and clean_oid in task_guids:
                _add_guid(task_guids.get(clean_oid))
            for guid in task_guids.values():
                _add_guid(guid)

    summary["task_code"] = matched_code
    if not guids_to_close:
        summary["skipped"] = "no_open_todos"
        return summary

    client = todo_client if todo_client is not None else _build_todo_client(dry_run=False)
    if client is None:
        summary["skipped"] = "todo_client_unavailable"
        return summary

    newly_completed: list[str] = []
    for guid in guids_to_close:
        try:
            res = client.complete_todo(guid)
            if res and res.ok:
                newly_completed.append(guid)
            else:
                summary["failed"].append(
                    {
                        "task_guid": guid,
                        "action": getattr(res, "action", "error"),
                        "error": getattr(res, "error", ""),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            summary["failed"].append({"task_guid": guid, "action": "error", "error": str(exc)})

    if newly_completed:
        with _SENT_TASKS_LOCK:
            sent_store = load_sent_tasks()
            cur_entry = (sent_store.get("tasks") or {}).get(matched_code)
            if isinstance(cur_entry, dict):
                merged = list(
                    dict.fromkeys(
                        [*(cur_entry.get("completed_task_guids") or []), *newly_completed]
                    )
                )
                cur_entry["completed_task_guids"] = merged
                sent_store["updated_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
                save_sent_tasks(sent_store)

    summary["completed"] = newly_completed
    summary["ok"] = not summary["failed"]
    return summary


def match_vip_tasks(tasks: list[dict], vip_cache: dict[str, dict]) -> list[dict]:
    matched: list[dict] = []
    for task in tasks:
        vip = vip_cache.get(task["vin"])
        if not vip:
            continue
        matched.append(
            {
                **task,
                "name": vip.get("name", ""),
                "customer_category": vip.get("customer_category", ""),
                "vip_level": vip.get("vip_level", ""),
                "vip_attrs": vip.get("vip_attrs", ""),
                "series": vip.get("series", ""),
            }
        )
    return matched


def select_recipients_for_alert(
    recipients: list[dict],
    *,
    region: str,
    vip_level: str,
) -> list[dict]:
    """区域 ∩ 提醒级别（精确匹配 VIP级别 字符串）。"""
    region = (region or "").strip()
    vip_level = (vip_level or "").strip()
    selected: list[dict] = []
    seen: set[str] = set()
    for r in recipients:
        open_id = (r.get("open_id") or "").strip()
        if not open_id or open_id in seen:
            continue
        regions = r.get("regions") or []
        levels = r.get("levels") or []
        if region and region not in regions:
            continue
        if vip_level and vip_level not in levels:
            continue
        # 缺区域或级别时不广播，避免误发
        if not region or not vip_level:
            continue
        seen.add(open_id)
        selected.append(r)
    return selected


def _normalize_role(recipient: dict) -> str:
    role = (recipient.get("role") or "").strip()
    if role == "supervisor":
        return "supervisor"
    return "admin"


def notify_matches(
    matches: list[dict],
    recipients: list[dict],
    *,
    dry_run: bool = False,
    test_phone: str | None = None,
    todo_client: Any = None,
) -> dict:
    sent_store = load_sent_tasks()
    already = sent_store.setdefault("tasks", {})
    client = (
        None
        if dry_run
        else (todo_client if todo_client is not None else _build_todo_client(dry_run=False))
    )

    result = {
        "matched": len(matches),
        "skipped_sent": 0,
        "skipped_no_recipient": 0,
        "tracking_upserted": 0,
        "to_send": 0,
        "sent": 0,
        "failed": 0,
        "todos_created": 0,
        "todos_failed": 0,
        "dry_run": dry_run,
        "details": [],
    }

    if not recipients and not test_phone:
        raise RuntimeError("无提醒人，请先同步多维表格「VIP 超级提醒」")

    test_targets: list[dict] = []
    if test_phone:
        oid = resolve_phone_to_open_id(test_phone) if not dry_run else f"dry_run:{test_phone}"
        if not oid and not dry_run:
            raise RuntimeError(f"测试手机号无法解析 open_id: {test_phone}")
        # 测试默认按督导，便于验证按钮与闭环
        test_targets = [
            {
                "name": "TEST",
                "open_id": oid or f"dry_run:{test_phone}",
                "role": "supervisor",
            }
        ]

    for item in matches:
        code = item["task_code"]
        already_sent = code in already

        if test_targets:
            targets = test_targets
        else:
            targets = select_recipients_for_alert(
                recipients,
                region=item.get("region") or "",
                vip_level=item.get("vip_level") or "",
            )

        if not targets:
            result["skipped_no_recipient"] += 1
            result["details"].append(
                {
                    "task_code": code,
                    "vin": item["vin"],
                    "name": item.get("name"),
                    "region": item.get("region"),
                    "vip_level": item.get("vip_level"),
                    "status": "skipped_no_recipient",
                    "recipients": [],
                }
            )
            print(
                f"[skip] {code} 无匹配提醒人 "
                f"区域={item.get('region')} 级别={item.get('vip_level')}"
            )
            continue

        if already_sent:
            result["skipped_sent"] += 1

        detail = {
            "task_code": code,
            "vin": item["vin"],
            "name": item.get("name"),
            "region": item.get("region"),
            "vip_level": item.get("vip_level"),
            "status": "pending",
            "recipients": [],
            "tracking": [],
        }

        ok_any = False
        need_send = not already_sent
        send_attempts = 0
        prev_entry = already.get(code) if isinstance(already.get(code), dict) else {}
        existing_task_guids = (
            dict(prev_entry.get("task_guids") or {})
            if isinstance(prev_entry.get("task_guids"), dict)
            else {}
        )
        task_guids: dict[str, str] = {}
        tracking_records: dict[str, dict[str, str]] = {}

        for t in targets:
            role = _normalize_role(t)
            rname = t.get("name") or t.get("open_id") or ""
            oid = t.get("open_id") or ""
            tracking_record_id = ""
            tracking_status = ""

            if is_supervisor_role(role):
                try:
                    tr = upsert_tracking_from_task(item, t, dry_run=dry_run)
                    tracking_record_id = tr.get("record_id") or ""
                    tracking_status = tr.get("status") or ""
                    result["tracking_upserted"] += 1
                    detail["tracking"].append(
                        {
                            "supervisor": rname,
                            "record_id": tracking_record_id,
                            "created": tr.get("created"),
                            "status": tracking_status,
                        }
                    )
                    print(
                        f"[tracking] {code} → {rname} "
                        f"{'新建' if tr.get('created') else '补全'} "
                        f"status={tracking_status or '-'} id={tracking_record_id or '-'}"
                    )
                except Exception as e:
                    print(f"[tracking-fail] {code} → {rname}: {e}")
                    detail["tracking"].append(
                        {"supervisor": rname, "error": str(e)}
                    )

            # 已发过 IM，或督导已闭环：只补全跟踪，不再发卡
            if not need_send:
                detail["recipients"].append(
                    {"name": rname, "role": role, "action": "skip_already_sent"}
                )
                continue
            if is_supervisor_role(role) and tracking_status == STATUS_DONE:
                detail["recipients"].append(
                    {"name": rname, "role": role, "action": "skip_already_closed"}
                )
                continue

            card = build_vip_alert_card(
                item,
                role=role,
                tracking_record_id=(
                    tracking_record_id
                    if tracking_record_id
                    else ("dry_run" if dry_run and is_supervisor_role(role) else "")
                )
                if is_supervisor_role(role)
                else "",
            )
            send_attempts += 1

            if dry_run:
                detail["recipients"].append(
                    {
                        "name": rname,
                        "role": role,
                        "action": "dry_run",
                        "todo_action": "dry_run",
                        "has_button": is_supervisor_role(role) and bool(tracking_record_id or dry_run),
                    }
                )
                print(
                    f"[dry-run] {code} VIN={item['vin']} {item.get('name')} "
                    f"{item.get('region')}/{item.get('vip_level')} "
                    f"→ {rname}({role})"
                )
                continue

            resp = send_card_message(oid, card)
            if resp:
                ok_any = True
                message_id = resp.get("message_id") or ""
                print(f"[sent] {code} → {rname}({role})")
                todo_res = _upsert_vip_todo(
                    client,
                    item,
                    open_id=oid,
                    role=role,
                    existing_task_guid="" if test_targets else existing_task_guids.get(oid, ""),
                    test_mode=bool(test_targets),
                )
                rec_detail: dict[str, Any] = {
                    "name": rname,
                    "role": role,
                    "action": "sent",
                    "message_id": message_id,
                }
                if todo_res is not None:
                    rec_detail["todo_action"] = todo_res.action
                    if todo_res.ok and todo_res.task_guid:
                        rec_detail["task_guid"] = todo_res.task_guid
                        result["todos_created"] += 1
                        if not test_targets:
                            task_guids[oid] = todo_res.task_guid
                            if is_supervisor_role(role) and tracking_record_id:
                                tracking_records[tracking_record_id] = {
                                    "open_id": oid,
                                    "task_guid": todo_res.task_guid,
                                }
                    elif not todo_res.ok and todo_res.action not in ("disabled", "skipped", "dry_run"):
                        result["todos_failed"] += 1
                        rec_detail["todo_error"] = todo_res.error
                detail["recipients"].append(rec_detail)
                if is_supervisor_role(role) and tracking_record_id:
                    try:
                        set_alert_triggered(tracking_record_id, message_id=message_id)
                    except Exception as e:
                        print(f"[tracking-trigger-fail] {code}: {e}")
            else:
                print(f"[fail] {code} → {rname}({role})")
                detail["recipients"].append(
                    {"name": rname, "role": role, "action": "failed"}
                )
            time.sleep(0.35)

        if need_send and send_attempts and not test_targets:
            sent_ids = {
                str(t.get("open_id") or "").strip()
                for t in targets
                if str(t.get("open_id") or "").strip()
            }
            for person in load_national_recipients():
                rname = person.get("name") or "全国收件人"
                vip_level = str(item.get("vip_level") or "").strip()
                if not national_level_matches(person.get("levels"), vip_level):
                    detail["recipients"].append(
                        {
                            "name": rname,
                            "role": "national",
                            "action": "skip_level",
                            "vip_level": vip_level,
                        }
                    )
                    print(f"[skip-level] {code} 全国抄送 {rname} 不收 {vip_level or '空级别'}")
                    continue
                oid = str(person.get("open_id") or "").strip()
                phone = str(person.get("phone") or "").strip()
                if not oid and phone and not dry_run:
                    oid = resolve_phone_to_open_id(phone) or ""
                if not oid or oid in sent_ids:
                    if oid and oid in sent_ids:
                        detail["recipients"].append(
                            {"name": rname, "role": "national", "action": "skip_duplicate"}
                        )
                    continue
                sent_ids.add(oid)
                card = build_vip_alert_card(item, role="admin", tracking_record_id="")
                send_attempts += 1
                if dry_run:
                    detail["recipients"].append(
                        {
                            "name": rname,
                            "role": "national",
                            "action": "dry_run",
                            "todo_action": "dry_run",
                            "has_button": False,
                        }
                    )
                    print(f"[dry-run] {code} 全国抄送 → {rname}")
                    continue
                resp = send_card_message(oid, card)
                if resp:
                    ok_any = True
                    print(f"[sent] {code} 全国抄送 → {rname}")
                    todo_res = _upsert_vip_todo(
                        client,
                        item,
                        open_id=oid,
                        role="national",
                        existing_task_guid=existing_task_guids.get(oid, ""),
                        test_mode=False,
                    )
                    nat_detail: dict[str, Any] = {
                        "name": rname,
                        "role": "national",
                        "action": "sent",
                        "message_id": resp.get("message_id") or "",
                    }
                    if todo_res is not None:
                        nat_detail["todo_action"] = todo_res.action
                        if todo_res.ok and todo_res.task_guid:
                            nat_detail["task_guid"] = todo_res.task_guid
                            result["todos_created"] += 1
                            task_guids[oid] = todo_res.task_guid
                        elif not todo_res.ok and todo_res.action not in ("disabled", "skipped", "dry_run"):
                            result["todos_failed"] += 1
                            nat_detail["todo_error"] = todo_res.error
                    detail["recipients"].append(nat_detail)
                else:
                    print(f"[fail] {code} 全国抄送 → {rname}")
                    detail["recipients"].append(
                        {"name": rname, "role": "national", "action": "failed"}
                    )
                time.sleep(0.35)

        if already_sent:
            detail["status"] = "skipped_sent_tracking_refreshed"
        elif dry_run:
            detail["status"] = "dry_run"
            if send_attempts:
                result["to_send"] += 1
        elif ok_any:
            recipient_names = [
                x.get("name")
                for x in detail["recipients"]
                if x.get("action") == "sent"
            ]
            if not test_targets:
                merged_guids = {**existing_task_guids, **task_guids}
                entry_payload: dict[str, Any] = {
                    "vin": item["vin"],
                    "sent_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
                    "name": item.get("name", ""),
                    "region": item.get("region", ""),
                    "vip_level": item.get("vip_level", ""),
                    "recipients": recipient_names,
                }
                if merged_guids:
                    entry_payload["task_guids"] = merged_guids
                if tracking_records:
                    entry_payload["tracking_records"] = tracking_records
                already[code] = entry_payload
            result["sent"] += 1
            result["to_send"] += 1
            detail["status"] = "sent"
        elif send_attempts == 0:
            # 无需发送（例如督导均已闭环）
            detail["status"] = "no_send_needed"
            if not dry_run and not test_targets and code not in already:
                already[code] = {
                    "vin": item["vin"],
                    "sent_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
                    "name": item.get("name", ""),
                    "region": item.get("region", ""),
                    "vip_level": item.get("vip_level", ""),
                    "recipients": [],
                    "note": "tracking_closed_or_empty",
                }
        else:
            result["failed"] += 1
            result["to_send"] += 1
            detail["status"] = "failed"

        result["details"].append(detail)

    if not dry_run and not test_targets and (result["sent"] or result["tracking_upserted"]):
        with _SENT_TASKS_LOCK:
            sent_store["updated_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
            save_sent_tasks(sent_store)

    return result


def run_match_and_notify(
    xlsx_path: str | Path,
    *,
    dry_run: bool = False,
    test_phone: str | None = None,
) -> dict:
    vip_cache = load_vip_cache()
    if not vip_cache:
        raise RuntimeError("VIP 缓存为空，请先运行 bitable_sync.py")

    tasks = import_maintenance_reminder_xlsx(xlsx_path)
    matches = match_vip_tasks(tasks, vip_cache)
    recipients = load_recipients_list()
    notify_result = notify_matches(
        matches, recipients, dry_run=dry_run, test_phone=test_phone
    )
    return {
        "xlsx": str(xlsx_path),
        "task_count": len(tasks),
        "vip_cache_count": len(vip_cache),
        "recipient_count": len(recipients),
        **notify_result,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("xlsx")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--test-phone", default="")
    args = parser.parse_args()
    out = run_match_and_notify(
        args.xlsx, dry_run=args.dry_run, test_phone=args.test_phone or None
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
