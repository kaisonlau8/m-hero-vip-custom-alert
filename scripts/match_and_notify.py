"""VIP VIN 匹配 + 按区域/级别路由提醒人 + 角色分卡 + 任务编码去重。"""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from bitable_sync import load_recipients_list, load_vip_cache  # noqa: E402
from directory_sync import (  # noqa: E402
    apply_store_groups_to_task,
    load_directory,
    load_national_recipients,
    national_level_matches,
    resolve_person_name,
    resolve_store_via_groups,
)
from feishu_client import (  # noqa: E402
    build_vip_alert_card,
    ensure_text_action_link,
    heroclaw_context,
    resolve_phone_to_open_id,
    send_card_message,
    send_text_message,
    vip_action_link,
    vip_card_buttons,
)
from import_excel import import_maintenance_reminder_xlsx  # noqa: E402
from privacy_utils import mask_sensitive_text  # noqa: E402
from time_utils import beijing_strftime, ensure_beijing_tz  # noqa: E402

try:
    from mhero_auth.heroclaw import NotifyConfigStore, render_template_text
except ImportError:  # pragma: no cover
    NotifyConfigStore = None  # type: ignore[assignment]
    render_template_text = None  # type: ignore[assignment]

NOTIFY_RULES_PATH = PLUGIN_ROOT / "data" / "heroclaw_notify_rules.json"


def get_vip_notify_store(path: Path | None = None):
    if NotifyConfigStore is None:
        return None
    return NotifyConfigStore("vip", path or NOTIFY_RULES_PATH)
from tracking_bitable import (  # noqa: E402
    STATUS_DONE,
    is_supervisor_role,
    set_alert_triggered,
    upsert_tracking_from_task,
)

ensure_beijing_tz()

SENT_TASKS_PATH = PLUGIN_ROOT / "data" / "sent_tasks.json"
TODO_SETTINGS_PATH = PLUGIN_ROOT / "config" / "todo_settings.json"
DEFAULT_TODO_SETTINGS = {
    "todo_for_supervisor": True,
    "todo_for_store": True,
}
_SENT_TASKS_LOCK = threading.Lock()
_TODO_SETTINGS_LOCK = threading.Lock()


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default


def normalize_todo_settings(raw: Any = None) -> dict[str, bool]:
    """规范化飞书待办创建对象配置（默认：督导与门店联络人均开启）。"""
    try:
        from mhero_auth.feishu_todo import normalize_todo_config

        return normalize_todo_config(
            raw,
            default_supervisor=DEFAULT_TODO_SETTINGS["todo_for_supervisor"],
            default_store=DEFAULT_TODO_SETTINGS["todo_for_store"],
        )
    except (ImportError, AttributeError):
        pass

    src = raw if isinstance(raw, dict) else {}
    return {
        "todo_for_supervisor": _coerce_bool(
            src.get("todo_for_supervisor"),
            DEFAULT_TODO_SETTINGS["todo_for_supervisor"],
        ),
        "todo_for_store": _coerce_bool(
            src.get("todo_for_store"),
            DEFAULT_TODO_SETTINGS["todo_for_store"],
        ),
    }


def load_todo_settings(path: Path | None = None) -> dict[str, bool]:
    target = Path(path) if path is not None else TODO_SETTINGS_PATH
    if not target.exists():
        return normalize_todo_settings(None)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return normalize_todo_settings(None)
    return normalize_todo_settings(data)


def save_todo_settings(data: Any, path: Path | None = None) -> dict[str, bool]:
    target = Path(path) if path is not None else TODO_SETTINGS_PATH
    normalized = normalize_todo_settings(data)
    payload = {
        **normalized,
        "updated_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _TODO_SETTINGS_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        tmp.replace(target)
    return normalized


def _norm_store_code(value: Any) -> str:
    return "".join(str(value or "").split()).upper()


def _norm_store_name(value: Any) -> str:
    return "".join(str(value or "").split()).casefold()


def _build_store_manager_index(directory: dict[str, Any] | None) -> tuple[dict[str, list[dict[str, str]]], dict[str, list[dict[str, str]]]]:
    by_code: dict[str, list[dict[str, str]]] = {}
    by_name: dict[str, list[dict[str, str]]] = {}
    if not isinstance(directory, dict):
        return by_code, by_name
    for store in directory.get("stores") or []:
        if not isinstance(store, dict):
            continue
        if str(store.get("status") or "active").strip().lower() == "retired":
            continue
        raw_mgrs = store.get("service_managers")
        if not isinstance(raw_mgrs, list) or not raw_mgrs:
            single = store.get("service_manager")
            raw_mgrs = [single] if isinstance(single, dict) else []
        managers: list[dict[str, str]] = []
        seen_keys: set[str] = set()
        for m in raw_mgrs:
            if not isinstance(m, dict):
                continue
            oid = str(m.get("open_id") or "").strip()
            name = str(m.get("name") or "").strip()
            phone = str(m.get("phone") or "").strip()
            if not oid and not phone:
                continue
            key = oid or phone
            if key in seen_keys:
                continue
            seen_keys.add(key)
            managers.append({"name": name, "phone": phone, "open_id": oid})
        if not managers:
            continue
        code_k = _norm_store_code(store.get("code"))
        name_k = _norm_store_name(store.get("name"))
        if code_k:
            by_code[code_k] = managers
        if name_k:
            by_name[name_k] = managers
        for alias in store.get("aliases") or []:
            ak = _norm_store_name(alias)
            if ak and ak not in by_name:
                by_name[ak] = managers
    # 补充 m-hero-groups 门店映射（旧店编码/原始门店名 → 110 家标准门店售后负责人）
    mappings = directory.get("store_mappings")
    if isinstance(mappings, dict):
        for raw_name, rec in mappings.items():
            if not isinstance(rec, dict) or rec.get("status") != "mapped":
                continue
            tc = _norm_store_code(rec.get("target_code"))
            if not tc or tc not in by_code:
                continue
            rc = _norm_store_code(rec.get("raw_code"))
            if rc and rc not in by_code:
                by_code[rc] = by_code[tc]
            rn = _norm_store_name(raw_name)
            if rn and rn not in by_name:
                by_name[rn] = by_code[tc]
    return by_code, by_name


def _lookup_store_managers(
    item: dict[str, Any],
    by_code: dict[str, list[dict[str, str]]],
    by_name: dict[str, list[dict[str, str]]],
) -> list[dict[str, str]]:
    resolved = resolve_store_via_groups(item.get("store_code", ""), item.get("store_name", ""))
    if resolved is not None:
        if resolved.get("status") == "non_store":
            return []
        if resolved.get("status") == "mapped":
            rc = _norm_store_code(resolved.get("code"))
            if rc and rc in by_code:
                return by_code[rc]
            rn = _norm_store_name(resolved.get("name"))
            if rn and rn in by_name:
                return by_name[rn]
    code_k = _norm_store_code(item.get("store_code"))
    if code_k and code_k in by_code:
        return by_code[code_k]
    name_k = _norm_store_name(item.get("store_name"))
    if name_k and name_k in by_name:
        return by_name[name_k]
    return []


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
    return vip_action_link("vip_task_matched")[0]


def _todo_extra_link_kwargs(fn: Any, *, action_url: str, action_label: str, event_type: str) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    try:
        params = inspect.signature(fn).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_varkw = False
    if has_varkw or "origin_title" in params:
        extra["origin_title"] = action_label
    if has_varkw or "action_url" in params:
        extra["action_url"] = action_url
    if has_varkw or "action_label" in params:
        extra["action_label"] = action_label
    if has_varkw or "event_type" in params:
        extra["event_type"] = event_type
    return extra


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
    if role == "store":
        store_label = store_name or str(item.get("store_code") or "").strip()
        vehicle_id = str(item.get("plate") or item.get("vin") or "").strip()
        target_part = " ".join(p for p in (store_label, vehicle_id) if p)
        summary = f"VIP维保跟进：{target_part}" if target_part else "VIP维保跟进"
    else:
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
    elif role == "store":
        lines.append("操作指引：请门店联络人及时跟进该 VIP 客户维保预约与进店接待服务。")
    elif role == "national":
        lines.append("角色说明：全国抄送提醒，同步知晓与督办。")
    else:
        lines.append("角色说明：区域管理员提醒。")

    n_store = get_vip_notify_store()
    if n_store is not None and n_store.path.exists() and render_template_text is not None:
        active_r = n_store.primary_rule_for_trigger("vip_task_matched")
        if active_r and active_r.get("todo_summary_template"):
            rendered_sum = render_template_text(active_r["todo_summary_template"], item, system_id="vip")
            if rendered_sum.strip():
                summary = rendered_sum.strip()

    return {
        "summary": mask_sensitive_text(summary),
        "description": mask_sensitive_text("\n".join(lines)),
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
    action_url, action_label = vip_action_link(
        "vip_task_matched",
        store_code=str(item.get("store_code") or "").strip().upper(),
    )
    desc_with_link = ensure_text_action_link(payload["description"], action_url, action_label)
    try:
        res = todo_client.upsert_todo(
            existing_task_guid,
            summary=payload["summary"],
            assignee_open_ids=[open_id],
            description=desc_with_link,
            due_at=payload["due_at"],
            origin_name="VIP 保养提醒",
            origin_url=action_url,
            system="m-hero-vip-custom-alert",
            dedup_key=dedup_key,
            **_todo_extra_link_kwargs(
                todo_client.upsert_todo,
                action_url=action_url,
                action_label=action_label,
                event_type="vip_task_matched",
            ),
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
        norm_task = apply_store_groups_to_task(task)
        matched.append(
            {
                **norm_task,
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


def vip_scope_matches(scope: str | None, vip_level: str | None) -> bool:
    """判断客户 VIP 级别是否命中通知管理中配置的适用 VIP 级别范围。"""
    raw = str(scope or "").strip()
    if not raw or raw in ("全部", "全部级别", "不限", "*", "ALL", "all"):
        return True
    level = str(vip_level or "").strip()
    if not level:
        return False
    tokens = [tok.strip() for tok in re.split(r"[,，、;/|\s]+", raw) if tok.strip()]
    if not tokens:
        return True
    if national_level_matches(tokens, level):
        return True
    level_low = level.lower()
    for tok in tokens:
        tok_low = tok.lower()
        if tok_low == level_low or tok_low in level_low:
            return True
    return False


def _render_vip_rule_message(
    item: dict[str, Any],
    *,
    role: str,
    vip_rule: dict[str, Any] | None,
    tracking_record_id: str = "",
    dry_run: bool = False,
) -> tuple[dict[str, Any], bool, str]:
    """根据通知管理规则渲染 VIP 卡片或纯文本内容（均附带单店/概览交互按钮或链接）。"""
    item_store_code = str(item.get("store_code") or "").strip().upper()
    item_buttons = vip_card_buttons(store_code=item_store_code)
    action_url = item_buttons[0]["url"]
    action_label = item_buttons[0]["label"]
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
        buttons=item_buttons,
    )
    use_text_msg = False
    text_msg = ""
    if vip_rule is not None and render_template_text is not None:
        c_title = mask_sensitive_text(render_template_text(vip_rule.get("title_template", ""), item, system_id="vip"))
        c_body = mask_sensitive_text(render_template_text(vip_rule.get("body_template", ""), item, system_id="vip"))
        if vip_rule.get("msg_format") == "text":
            use_text_msg = True
            raw_text = f"{c_title}\n{c_body}".strip() if c_title else c_body
            text_msg = ensure_text_action_link(raw_text, action_url, action_label)
        else:
            if c_title:
                card["header"]["title"]["content"] = c_title
            if c_body and card.get("elements") and isinstance(card["elements"][0].get("text"), dict):
                card["elements"][0]["text"]["content"] = c_body
    return card, use_text_msg, text_msg


def notify_matches(
    matches: list[dict],
    recipients: list[dict],
    *,
    dry_run: bool = False,
    test_phone: str | None = None,
    todo_client: Any = None,
    todo_settings: dict[str, bool] | None = None,
) -> dict:
    sent_store = load_sent_tasks()
    already = sent_store.setdefault("tasks", {})
    todo_cfg = (
        normalize_todo_settings(todo_settings)
        if todo_settings is not None
        else load_todo_settings()
    )
    todo_for_supervisor = bool(todo_cfg["todo_for_supervisor"])
    todo_for_store = bool(todo_cfg["todo_for_store"])
    send_im_notify = True
    vip_rule = None
    vip_roles_set: set[str] = set()
    vip_d_mode = "both"
    vip_scope = ""
    allow_store_role = False
    allow_national = True
    custom_recipients_list: list[dict[str, str]] = []
    n_store = get_vip_notify_store()
    if n_store is not None and n_store.path.exists():
        vip_rule = n_store.primary_rule_for_trigger("vip_task_matched")
        if vip_rule is None:
            return {
                "matched": len(matches),
                "skipped_sent": 0,
                "skipped_by_scope": 0,
                "skipped_no_recipient": 0,
                "tracking_upserted": 0,
                "to_send": 0,
                "sent": 0,
                "failed": 0,
                "todos_created": 0,
                "todos_failed": 0,
                "todo_settings": dict(todo_cfg),
                "dry_run": dry_run,
                "disabled_by_notify_rule": True,
                "details": [],
            }
        vip_d_mode = str(vip_rule.get("delivery_mode") or "both")
        send_im_notify = vip_d_mode in ("notify", "both")
        vip_roles_set = set(vip_rule.get("recipient_roles") or [])
        vip_scope = str((vip_rule.get("trigger_params") or {}).get("vip_scope") or "").strip()
        allow_store_role = "store" in vip_roles_set
        allow_national = (not vip_roles_set) or ("national" in vip_roles_set)
        custom_recipients_list = [
            {
                "name": str(cr.get("name") or "额外接收人").strip(),
                "phone": str(cr.get("phone") or "").strip(),
                "open_id": str(cr.get("open_id") or "").strip(),
                "levels": [],
                "_is_custom": True,
            }
            for cr in (vip_rule.get("custom_recipients") or [])
            if isinstance(cr, dict) and (cr.get("phone") or cr.get("open_id"))
        ]
        if todo_settings is None:
            todo_for_supervisor = (vip_d_mode in ("todo", "both")) and bool(
                vip_roles_set & {"supervisor", "national", "admin"}
            )
            todo_for_store = (vip_d_mode in ("todo", "both")) and allow_store_role
    store_by_code: dict[str, list[dict[str, str]]] = {}
    store_by_name: dict[str, list[dict[str, str]]] = {}
    if todo_for_store or (vip_rule is not None and allow_store_role):
        try:
            store_by_code, store_by_name = _build_store_manager_index(load_directory())
        except Exception as exc:  # noqa: BLE001
            print(f"[todo-warn] 加载门店目录失败（跳过门店提醒/待办）: {exc}")

    client = (
        None
        if dry_run
        else (todo_client if todo_client is not None else _build_todo_client(dry_run=False))
    )

    result = {
        "matched": len(matches),
        "skipped_sent": 0,
        "skipped_by_scope": 0,
        "skipped_no_recipient": 0,
        "tracking_upserted": 0,
        "to_send": 0,
        "sent": 0,
        "failed": 0,
        "todos_created": 0,
        "todos_failed": 0,
        "todo_settings": dict(todo_cfg),
        "dry_run": dry_run,
        "details": [],
    }

    has_non_regional_rule_targets = (
        vip_rule is not None and (allow_store_role or allow_national or bool(custom_recipients_list))
    )
    if not recipients and not test_phone and not has_non_regional_rule_targets:
        raise RuntimeError("无提醒人，请先同步多维表格「VIP 超级提醒」")

    test_targets: list[dict] = []
    if test_phone:
        oid = resolve_phone_to_open_id(test_phone) if not dry_run else f"dry_run:{test_phone}"
        if not oid and not dry_run:
            raise RuntimeError(f"测试手机号无法解析 open_id: {test_phone}")
        # 测试默认按督导，便于验证按钮与闭环，同时解析测试接收人真实姓名
        test_name = resolve_person_name(open_id=oid or "", phone=test_phone) or "测试接收人"
        test_targets = [
            {
                "name": test_name,
                "open_id": oid or f"dry_run:{test_phone}",
                "role": "supervisor",
            }
        ]

    for raw_item in matches:
        item = apply_store_groups_to_task(raw_item)
        item_store_code = str(item.get("store_code") or "").strip().upper()
        item_buttons = vip_card_buttons(store_code=item_store_code)
        vip_action_url = item_buttons[0]["url"]
        vip_action_label = item_buttons[0]["label"]
        code = item["task_code"]
        already_sent = code in already

        if not test_targets and item.get("_store_group_status") == "non_store":
            result["skipped_no_recipient"] += 1
            result["details"].append(
                {
                    "task_code": code,
                    "vin": item["vin"],
                    "name": item.get("name"),
                    "region": item.get("region"),
                    "vip_level": item.get("vip_level"),
                    "status": "skipped_non_store",
                    "recipients": [],
                }
            )
            continue

        if vip_rule is not None and not test_targets:
            if not vip_scope_matches(vip_scope, item.get("vip_level")):
                result["skipped_by_scope"] += 1
                result["details"].append(
                    {
                        "task_code": code,
                        "vin": item["vin"],
                        "name": item.get("name"),
                        "region": item.get("region"),
                        "vip_level": item.get("vip_level"),
                        "status": "skipped_by_scope",
                        "recipients": [],
                    }
                )
                continue

        if test_targets:
            targets = test_targets
        else:
            targets = select_recipients_for_alert(
                recipients,
                region=item.get("region") or "",
                vip_level=item.get("vip_level") or "",
            )
            if vip_rule is not None and vip_roles_set:
                targets = [t for t in targets if _normalize_role(t) in vip_roles_set]

        nat_candidates_pre: list[dict[str, Any]] = []
        store_mgrs_pre: list[dict[str, str]] = []
        if vip_rule is not None and not test_targets:
            if allow_national:
                nat_candidates_pre.extend(load_national_recipients())
            nat_candidates_pre.extend(custom_recipients_list)
            if allow_store_role or todo_for_store:
                store_mgrs_pre = _lookup_store_managers(item, store_by_code, store_by_name)
            has_eligible_nat = any(
                p.get("_is_custom") or national_level_matches(p.get("levels"), str(item.get("vip_level") or "").strip())
                for p in nat_candidates_pre
            )
            has_any_recipient = bool(targets) or has_eligible_nat or bool(store_mgrs_pre)
        else:
            has_any_recipient = bool(targets)

        if not has_any_recipient:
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
        todo_assigned_oids: set[str] = set()

        for t in targets:
            role = _normalize_role(t)
            oid = t.get("open_id") or ""
            rname = (
                resolve_person_name(
                    open_id=oid,
                    phone=str(t.get("phone") or ""),
                    name=str(t.get("name") or ""),
                )
                or str(t.get("name") or "").strip()
                or "区域督导"
            )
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

            card, use_text_msg, text_msg = _render_vip_rule_message(
                item,
                role=role,
                vip_rule=vip_rule,
                tracking_record_id=tracking_record_id,
                dry_run=dry_run,
            )
            send_attempts += 1

            if dry_run:
                if todo_for_supervisor and oid:
                    todo_assigned_oids.add(oid)
                detail["recipients"].append(
                    {
                        "name": rname,
                        "role": role,
                        "action": "dry_run",
                        "todo_action": "dry_run" if todo_for_supervisor else "disabled_by_config",
                        "has_button": is_supervisor_role(role) and bool(tracking_record_id or dry_run),
                    }
                )
                print(
                    f"[dry-run] {code} VIN={item['vin']} {item.get('name')} "
                    f"{item.get('region')}/{item.get('vip_level')} "
                    f"→ {rname}({role})"
                )
                continue

            with heroclaw_context(
                system_id="vip",
                scene=(vip_rule["name"] if vip_rule else "VIP 客户保养招揽跟进提醒"),
                rule_id=(vip_rule["id"] if vip_rule else "vip_maintenance_due"),
                event_type="vip_task_matched",
                action_url=vip_action_url,
                action_label=vip_action_label,
                buttons=item_buttons,
                recipient_name=rname,
                recipient_role=role,
                region=str(item.get("region") or ""),
                store_code=item_store_code,
                store_name=str(item.get("store_name") or ""),
                biz_key=code,
            ):
                if send_im_notify:
                    resp = send_text_message(oid, text_msg) if use_text_msg else send_card_message(oid, card)
                else:
                    resp = {"message_id": ""}
                if resp:
                    ok_any = True
                    message_id = resp.get("message_id") or ""
                    print(f"[sent] {code} → {rname}({role})")
                    rec_detail: dict[str, Any] = {
                        "name": rname,
                        "role": role,
                        "action": "sent",
                        "message_id": message_id,
                    }
                    if not test_targets and is_supervisor_role(role) and tracking_record_id:
                        tracking_records[tracking_record_id] = {
                            "open_id": oid,
                            "task_guid": "",
                        }
                    if todo_for_supervisor:
                        if oid:
                            todo_assigned_oids.add(oid)
                        todo_res = _upsert_vip_todo(
                            client,
                            item,
                            open_id=oid,
                            role=role,
                            existing_task_guid="" if test_targets else existing_task_guids.get(oid, ""),
                            test_mode=bool(test_targets),
                        )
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
                    else:
                        rec_detail["todo_action"] = "disabled_by_config"
                    detail["recipients"].append(rec_detail)
                    if is_supervisor_role(role) and tracking_record_id and message_id:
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

        sent_ids = {
            str(t.get("open_id") or "").strip()
            for t in targets
            if str(t.get("open_id") or "").strip()
        }

        if need_send and not test_targets and (send_attempts or vip_rule is not None):
            if vip_rule is not None:
                nat_candidates = list(nat_candidates_pre)
            else:
                nat_candidates = list(load_national_recipients())
            for person in nat_candidates:
                is_custom = bool(person.get("_is_custom"))
                rec_role = "custom" if is_custom else "national"
                rname = person.get("name") or ("额外接收人" if is_custom else "全国收件人")
                vip_level = str(item.get("vip_level") or "").strip()
                if not is_custom and not national_level_matches(person.get("levels"), vip_level):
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
                if not oid and dry_run and phone:
                    oid = f"dry_run:{phone}"
                if not oid or oid in sent_ids:
                    if oid and oid in sent_ids:
                        detail["recipients"].append(
                            {"name": rname, "role": rec_role, "action": "skip_duplicate"}
                        )
                    continue
                rname = (
                    resolve_person_name(open_id=oid, phone=phone, name=str(person.get("name") or ""))
                    or rname
                )
                sent_ids.add(oid)
                card, nat_use_text, nat_text = _render_vip_rule_message(
                    item,
                    role="admin",
                    vip_rule=vip_rule,
                    tracking_record_id="",
                    dry_run=dry_run,
                )
                create_this_todo = (vip_d_mode in ("todo", "both")) if is_custom else todo_for_supervisor
                send_attempts += 1
                if dry_run:
                    if create_this_todo and oid:
                        todo_assigned_oids.add(oid)
                    detail["recipients"].append(
                        {
                            "name": rname,
                            "role": rec_role,
                            "action": "dry_run",
                            "todo_action": "dry_run" if create_this_todo else "disabled_by_config",
                            "has_button": False,
                        }
                    )
                    print(f"[dry-run] {code} {'额外接收人' if is_custom else '全国抄送'} → {rname}")
                    continue
                with heroclaw_context(
                    system_id="vip",
                    scene=(vip_rule["name"] if vip_rule else "VIP 客户保养招揽跟进提醒"),
                    rule_id=(vip_rule["id"] if vip_rule else "vip_maintenance_due"),
                    event_type="vip_task_matched",
                    action_url=vip_action_url,
                    action_label=vip_action_label,
                    buttons=item_buttons,
                    recipient_name=rname,
                    recipient_role=rec_role,
                    region=str(item.get("region") or ""),
                    store_code=item_store_code,
                    store_name=str(item.get("store_name") or ""),
                    biz_key=code,
                ):
                    resp = (
                        (send_text_message(oid, nat_text) if nat_use_text else send_card_message(oid, card))
                        if send_im_notify
                        else {"message_id": ""}
                    )
                    if resp:
                        ok_any = True
                        print(f"[sent] {code} {'额外接收人' if is_custom else '全国抄送'} → {rname}")
                        nat_detail: dict[str, Any] = {
                            "name": rname,
                            "role": rec_role,
                            "action": "sent",
                            "message_id": resp.get("message_id") or "",
                        }
                        if create_this_todo:
                            if oid:
                                todo_assigned_oids.add(oid)
                            todo_res = _upsert_vip_todo(
                                client,
                                item,
                                open_id=oid,
                                role="national",
                                existing_task_guid=existing_task_guids.get(oid, ""),
                                test_mode=False,
                            )
                            if todo_res is not None:
                                nat_detail["todo_action"] = todo_res.action
                                if todo_res.ok and todo_res.task_guid:
                                    nat_detail["task_guid"] = todo_res.task_guid
                                    result["todos_created"] += 1
                                    task_guids[oid] = todo_res.task_guid
                                elif not todo_res.ok and todo_res.action not in ("disabled", "skipped", "dry_run"):
                                    result["todos_failed"] += 1
                                    nat_detail["todo_error"] = todo_res.error
                        else:
                            nat_detail["todo_action"] = "disabled_by_config"
                        detail["recipients"].append(nat_detail)
                    else:
                        print(f"[fail] {code} {'额外接收人' if is_custom else '全国抄送'} → {rname}")
                        detail["recipients"].append(
                            {"name": rname, "role": rec_role, "action": "failed"}
                        )
                time.sleep(0.35)

        run_store_branch = (
            need_send
            and not test_targets
            and (
                (vip_rule is not None and (allow_store_role or todo_for_store))
                or (vip_rule is None and send_attempts and todo_for_store)
            )
        )
        if run_store_branch:
            store_mgrs = (
                list(store_mgrs_pre)
                if vip_rule is not None
                else _lookup_store_managers(item, store_by_code, store_by_name)
            )
            store_todo_entries: list[dict[str, Any]] = []
            for mgr in store_mgrs:
                mgr_name = str(mgr.get("name") or "门店联络人").strip()
                mgr_oid = str(mgr.get("open_id") or "").strip()
                mgr_phone = str(mgr.get("phone") or "").strip()
                if not mgr_oid and mgr_phone and not dry_run:
                    try:
                        mgr_oid = resolve_phone_to_open_id(mgr_phone) or ""
                    except Exception as exc:  # noqa: BLE001
                        print(f"[todo-warn] 门店联络人手机号解析失败 ({mgr_name}): {exc}")
                if not mgr_oid and dry_run and mgr_phone:
                    mgr_oid = f"dry_run:{mgr_phone}"
                if not mgr_oid:
                    continue
                mgr_name = (
                    resolve_person_name(open_id=mgr_oid, phone=mgr_phone, name=str(mgr.get("name") or ""))
                    or mgr_name
                )

                if vip_rule is not None and allow_store_role and send_im_notify and mgr_oid not in sent_ids:
                    sent_ids.add(mgr_oid)
                    card, st_use_text, st_text = _render_vip_rule_message(
                        item,
                        role="store",
                        vip_rule=vip_rule,
                        tracking_record_id="",
                        dry_run=dry_run,
                    )
                    send_attempts += 1
                    if dry_run:
                        detail["recipients"].append(
                            {
                                "name": mgr_name,
                                "role": "store",
                                "action": "dry_run",
                                "todo_action": "dry_run" if todo_for_store else "disabled_by_config",
                                "has_button": False,
                            }
                        )
                    else:
                        with heroclaw_context(
                            system_id="vip",
                            scene=(vip_rule["name"] if vip_rule else "VIP 客户保养招揽跟进提醒"),
                            rule_id=(vip_rule["id"] if vip_rule else "vip_maintenance_due"),
                            event_type="vip_task_matched",
                            action_url=vip_action_url,
                            action_label=vip_action_label,
                            buttons=item_buttons,
                            recipient_name=mgr_name,
                            recipient_role="store",
                            region=str(item.get("region") or ""),
                            store_code=item_store_code,
                            store_name=str(item.get("store_name") or ""),
                            biz_key=code,
                        ):
                            resp = (
                                send_text_message(mgr_oid, st_text)
                                if st_use_text
                                else send_card_message(mgr_oid, card)
                            )
                        if resp:
                            ok_any = True
                            detail["recipients"].append(
                                {
                                    "name": mgr_name,
                                    "role": "store",
                                    "action": "sent",
                                    "message_id": resp.get("message_id") or "",
                                }
                            )
                        else:
                            detail["recipients"].append(
                                {"name": mgr_name, "role": "store", "action": "failed"}
                            )
                        time.sleep(0.35)

                if not todo_for_store:
                    continue
                if mgr_oid in todo_assigned_oids:
                    store_todo_entries.append(
                        {"name": mgr_name, "open_id": mgr_oid, "role": "store", "todo_action": "skip_duplicate"}
                    )
                    continue
                todo_assigned_oids.add(mgr_oid)
                if dry_run:
                    send_attempts += 1
                    store_todo_entries.append(
                        {"name": mgr_name, "open_id": mgr_oid, "role": "store", "todo_action": "dry_run"}
                    )
                    continue
                if vip_rule is None and not ok_any:
                    continue
                if vip_rule is not None:
                    send_attempts += 1
                with heroclaw_context(
                    system_id="vip",
                    scene=(vip_rule["name"] if vip_rule else "VIP 客户保养招揽跟进提醒"),
                    rule_id=(vip_rule["id"] if vip_rule else "vip_maintenance_due"),
                    event_type="vip_task_matched",
                    action_url=vip_action_url,
                    action_label=vip_action_label,
                    buttons=item_buttons,
                    recipient_name=mgr_name,
                    recipient_role="store",
                    region=str(item.get("region") or ""),
                    store_code=item_store_code,
                    store_name=str(item.get("store_name") or ""),
                    biz_key=code,
                ):
                    todo_res = _upsert_vip_todo(
                        client,
                        item,
                        open_id=mgr_oid,
                        role="store",
                        existing_task_guid=existing_task_guids.get(mgr_oid, ""),
                        test_mode=False,
                    )
                entry_info: dict[str, Any] = {
                    "name": mgr_name,
                    "open_id": mgr_oid,
                    "role": "store",
                }
                if todo_res is not None:
                    entry_info["todo_action"] = todo_res.action
                    if todo_res.ok and todo_res.task_guid:
                        ok_any = True
                        entry_info["task_guid"] = todo_res.task_guid
                        result["todos_created"] += 1
                        task_guids[mgr_oid] = todo_res.task_guid
                    elif not todo_res.ok and todo_res.action not in ("disabled", "skipped", "dry_run"):
                        result["todos_failed"] += 1
                        entry_info["todo_error"] = todo_res.error
                store_todo_entries.append(entry_info)
            if store_todo_entries:
                detail["store_todos"] = store_todo_entries

        if already_sent:
            detail["status"] = "skipped_sent_tracking_refreshed"
        elif dry_run:
            detail["status"] = "dry_run"
            if send_attempts:
                result["to_send"] += 1
        elif ok_any:
            recipient_names = list(
                dict.fromkeys(
                    [
                        x.get("name")
                        for x in detail["recipients"]
                        if x.get("action") == "sent" and x.get("name")
                    ]
                    + [
                        x.get("name")
                        for x in (detail.get("store_todos") or [])
                        if x.get("task_guid") and x.get("name")
                    ]
                )
            )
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
                if tracking_records and merged_guids:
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
    xlsx_path: str | Path | None = None,
    *,
    tasks: list[dict[str, Any]] | None = None,
    source_label: str = "",
    dry_run: bool = False,
    test_phone: str | None = None,
) -> dict:
    vip_cache = load_vip_cache()
    if not vip_cache:
        raise RuntimeError("VIP 缓存为空，请先运行 bitable_sync.py")

    if tasks is None:
        if not xlsx_path:
            raise ValueError("必须提供保养提醒任务列表或 Excel 文件路径")
        tasks = import_maintenance_reminder_xlsx(xlsx_path)
    label = source_label or (str(xlsx_path) if xlsx_path else "dms_hub:maintenance_reminders")
    matches = match_vip_tasks(tasks, vip_cache)
    recipients = load_recipients_list()
    notify_result = notify_matches(
        matches, recipients, dry_run=dry_run, test_phone=test_phone
    )
    return {
        "xlsx": label,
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
