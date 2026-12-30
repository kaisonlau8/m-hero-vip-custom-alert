#!/usr/bin/env python3
"""VIP 保养提醒 Web 控制台（端口 9002）—— 从 DMS 数据同步控制台读取保养任务并执行匹配提醒。"""

from __future__ import annotations

import argparse
from html import escape
import inspect
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from flask import Flask, abort, g, jsonify, redirect, render_template, request, send_from_directory, url_for

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent

_env_file = PLUGIN_ROOT / ".env"
if _env_file.exists():
    try:
        from dotenv import load_dotenv

        load_dotenv(_env_file)
    except ImportError:
        for line in _env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip("'").strip('"')
            if key and key not in os.environ:
                os.environ[key] = value

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dms_client import fetch_maintenance_reminders, get_hub_status  # noqa: E402
from privacy_utils import mask_sensitive_obj, mask_sensitive_text  # noqa: E402
from time_utils import beijing_now, beijing_strftime, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

app = Flask(
    __name__,
    template_folder=str(PLUGIN_ROOT / "templates"),
)

_ds_cache: dict[str, str] = {}


def _ds(name: str) -> str:
    if name not in _ds_cache:
        _ds_cache[name] = (PLUGIN_ROOT / "ds" / name).read_text(encoding="utf-8")
    return _ds_cache[name]


app.jinja_env.globals["ds_css"] = lambda: _ds("antd-lite.css")
app.jinja_env.globals["ds_sprite"] = lambda: _ds("sprite.svg")
app.jinja_env.globals["ds_cards"] = lambda: _ds("cards.js")
app.jinja_env.globals["ds_feedback_css"] = lambda: _ds("feedback.css")
app.jinja_env.globals["ds_feedback"] = lambda: _ds("feedback.js")


@app.get("/ds/brand/<path:name>")
def ds_brand(name: str):
    return send_from_directory(str(PLUGIN_ROOT / "ds" / "brand"), name)


@app.get("/favicon.ico")
def favicon_ico():
    return send_from_directory(str(PLUGIN_ROOT / "ds" / "brand"), "favicon.ico")


from mhero_auth.flask_adapter import init_app as _mhero_auth_init  # noqa: E402

_mhero_auth_init(
    app,
    "vip",
    default_mode="off",
    public_paths=["/feishu/card"],
    public_get_paths=["/healthz", "/ds/brand/*", "/favicon.ico"],
    userbar=True,
)


def _resolve_runtime_dir() -> Path:
    explicit = (os.getenv("VIP_RUNTIME_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    shared = (os.getenv("DFMC_DMS_SESSION_HOME") or "").strip()
    if shared:
        return (Path(shared).expanduser() / ".runtime").resolve()
    return (PLUGIN_ROOT / ".runtime").resolve()


RUNTIME_DIR = _resolve_runtime_dir()


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "vip-custom-alert"})


def _entity_host_header() -> str:
    try:
        return str(request.headers.get("X-Forwarded-Host") or request.host or "").strip()
    except RuntimeError:
        return ""


def _fallback_segments_base(host_header: str = "") -> str:
    host = str(host_header or "").split(",")[0].strip().split("/")[0].split(":")[0].lower()
    groups_disabled = (os.getenv("MHERO_GROUPS_DISABLE") or "").strip().lower() in ("1", "true", "yes", "on")
    groups_url = (os.getenv("MHERO_GROUPS_URL") or "").strip().rstrip("/")
    if host in ("127.0.0.1", "localhost", "testserver") and groups_url and not groups_disabled:
        return groups_url
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    return f"{base or 'https://sso-after-sales.m-hero.com'}/segments"


def _vehicle_profile_url(vin: str | None, *, host_header: str = "") -> str:
    val = str(vin or "").strip().upper()
    if not val:
        return ""
    try:
        from mhero_auth.store_groups import vehicle_profile_url as _shared_vurl

        return str(_shared_vurl(val, host_header=host_header) or "")
    except Exception:  # noqa: BLE001
        return f"{_fallback_segments_base(host_header)}/vehicles/{quote(val, safe='')}"


def _owner_profile_url(owner_id: str | None, *, host_header: str = "") -> str:
    val = str(owner_id or "").strip()
    if not val:
        return ""
    try:
        from mhero_auth.store_groups import owner_profile_url as _shared_ourl

        return str(_shared_ourl(val, host_header=host_header) or "")
    except Exception:  # noqa: BLE001
        return f"{_fallback_segments_base(host_header)}/owners/{quote(val, safe='')}"


def _lookup_vehicles_owners(
    vins=(),
    owner_ids=(),
    *,
    host_header: str = "",
) -> dict[str, dict[str, Any]]:
    try:
        from mhero_auth.store_groups import lookup_vehicles_owners as _shared_lookup

        res = _shared_lookup(vins=vins, owner_ids=owner_ids, host_header=host_header)
        if isinstance(res, dict):
            return {
                "by_vin": res.get("by_vin") if isinstance(res.get("by_vin"), dict) else {},
                "by_owner": res.get("by_owner") if isinstance(res.get("by_owner"), dict) else {},
            }
    except Exception:  # noqa: BLE001
        pass
    return {"by_vin": {}, "by_owner": {}}


def _load_vip_reminder_rows(*, host_header: str = "", limit: int = 100) -> dict[str, Any]:
    """汇总当前待跟进及最近已提醒的 VIP 保养车辆与车主明细，并补齐人/车专属档案直链。"""
    from bitable_sync import load_vip_cache
    from dms_client import _read_local_reminders
    from match_and_notify import load_sent_tasks, match_vip_tasks

    try:
        vip_cache = load_vip_cache() or {}
    except Exception:  # noqa: BLE001
        vip_cache = {}
    try:
        sent_tasks = (load_sent_tasks() or {}).get("tasks") or {}
    except Exception:  # noqa: BLE001
        sent_tasks = {}

    raw_rows: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    local_payload = None
    try:
        local_payload = _read_local_reminders()
    except Exception:  # noqa: BLE001
        local_payload = None

    if isinstance(local_payload, dict) and isinstance(local_payload.get("records"), list) and vip_cache:
        try:
            matched = match_vip_tasks(local_payload["records"], vip_cache)
        except Exception:  # noqa: BLE001
            matched = []
        for item in matched:
            if item.get("_store_group_status") == "non_store":
                continue
            code = str(item.get("task_code") or "").strip()
            vin = str(item.get("vin") or "").strip().upper()
            if not vin:
                continue
            if code:
                seen_codes.add(code)
            sent_entry = sent_tasks.get(code) if code and isinstance(sent_tasks.get(code), dict) else None
            is_sent = sent_entry is not None
            raw_rows.append(
                {
                    "task_code": code,
                    "vin": vin,
                    "status": "sent" if is_sent else "pending",
                    "status_label": "已提醒" if is_sent else "待提醒",
                    "name": str(item.get("name") or item.get("owner_name") or "").strip(),
                    "vip_level": str(item.get("vip_level") or "").strip(),
                    "store_name": str(item.get("store_name") or "").strip(),
                    "region": str(item.get("region") or "").strip(),
                    "series": str(item.get("aftersales_series") or item.get("series") or "").strip(),
                    "task_type": str(item.get("task_type") or "保养提醒").strip(),
                    "due_at": str(item.get("due_at") or "").strip(),
                    "sent_at": str((sent_entry or {}).get("sent_at") or "").strip(),
                    "sort_ts": str((sent_entry or {}).get("sent_at") or item.get("due_at") or item.get("created_at") or "").strip(),
                }
            )

    # 补充历史已提醒任务（未出现在当前本地保养列表中的最近发送记录）
    if isinstance(sent_tasks, dict):
        for code, entry in sent_tasks.items():
            if not isinstance(entry, dict) or code in seen_codes:
                continue
            vin = str(entry.get("vin") or "").strip().upper()
            if not vin:
                continue
            vip_info = vip_cache.get(vin) if isinstance(vip_cache, dict) else None
            vip_info = vip_info if isinstance(vip_info, dict) else {}
            raw_rows.append(
                {
                    "task_code": str(code),
                    "vin": vin,
                    "status": "sent",
                    "status_label": "已提醒",
                    "name": str(entry.get("name") or vip_info.get("name") or "").strip(),
                    "vip_level": str(entry.get("vip_level") or vip_info.get("vip_level") or "").strip(),
                    "store_name": str(entry.get("store_name") or "").strip(),
                    "region": str(entry.get("region") or "").strip(),
                    "series": str(vip_info.get("series") or "").strip(),
                    "task_type": str(entry.get("task_type") or "保养提醒").strip(),
                    "due_at": str(entry.get("due_at") or "").strip(),
                    "sent_at": str(entry.get("sent_at") or "").strip(),
                    "sort_ts": str(entry.get("sent_at") or "").strip(),
                }
            )

    pending_rows = [r for r in raw_rows if r["status"] == "pending"]
    sent_rows = [r for r in raw_rows if r["status"] == "sent"]
    pending_rows.sort(key=lambda r: (r["due_at"] or "9999-99-99", r["vin"]))
    sent_rows.sort(key=lambda r: r["sent_at"], reverse=True)
    ordered = (pending_rows + sent_rows)[: max(1, int(limit))]

    vins = [r["vin"] for r in ordered if r["vin"]]
    lookup = _lookup_vehicles_owners(vins=vins, host_header=host_header) if vins else {"by_vin": {}, "by_owner": {}}
    by_vin = lookup.get("by_vin") or {}

    items: list[dict[str, Any]] = []
    for row in ordered:
        vin = row["vin"]
        vinfo = by_vin.get(vin) if isinstance(by_vin, dict) else None
        vinfo = vinfo if isinstance(vinfo, dict) else {}
        vehicle_url = str(vinfo.get("vehicle_url") or "").strip() or _vehicle_profile_url(
            vin, host_header=host_header
        )
        owner_id = str(
            vinfo.get("primary_person_id")
            or vinfo.get("owner_id")
            or vinfo.get("user_id")
            or ""
        ).strip()
        archive_name = str(
            vinfo.get("primary_person_name")
            or vinfo.get("owner_name")
            or vinfo.get("user_name")
            or ""
        ).strip()
        owner_url = ""
        if owner_id:
            owner_url = str(vinfo.get("owner_url") or "").strip() or _owner_profile_url(
                owner_id, host_header=host_header
            )
        owner_name = mask_sensitive_text(archive_name or row["name"])
        store_name = mask_sensitive_text(row["store_name"] or str(vinfo.get("store_name") or "").strip())
        items.append(
            {
                "task_code": row["task_code"],
                "vin": vin,
                "vehicle_url": vehicle_url,
                "owner_id": owner_id,
                "owner_name": owner_name,
                "owner_url": owner_url,
                "status": row["status"],
                "status_label": row["status_label"],
                "vip_level": mask_sensitive_text(row["vip_level"]),
                "store_name": store_name,
                "region": mask_sensitive_text(row["region"]),
                "series": mask_sensitive_text(row["series"] or str(vinfo.get("series") or "").strip()),
                "task_type": mask_sensitive_text(row["task_type"]),
                "due_at": row["due_at"],
                "sent_at": row["sent_at"],
                "time_display": row["sent_at"] or row["due_at"] or "—",
            }
        )

    return {
        "total": len(pending_rows) + len(sent_rows),
        "pending_count": len(pending_rows),
        "sent_count": len(sent_rows),
        "items": items,
    }


@app.route("/")
def dashboard():
    hub_info = get_hub_status()
    reminders = _load_vip_reminder_rows(host_header=_entity_host_header())
    return render_template(
        "dashboard.html",
        hub_info=hub_info,
        reminders=reminders,
    )


@app.route("/api/vip/reminders")
def api_vip_reminders():
    data = _load_vip_reminder_rows(host_header=_entity_host_header())
    return jsonify({"ok": True, **data})


def _can_edit_todo_settings() -> bool:
    sess = getattr(g, "mhero_session", None)
    if sess is None:
        return True
    if getattr(sess, "via", "") == "auth-off":
        dev_role = (os.getenv("VIP_DEV_ROLE") or "admin").strip().lower()
        return dev_role == "admin"
    return getattr(sess, "role", "") == "admin"


def _require_todo_admin(*, as_json: bool = False):
    if _can_edit_todo_settings():
        return None
    msg = "权限不足：仅管理员可修改飞书待办创建配置"
    if as_json:
        return jsonify({"ok": False, "error": "forbidden", "message": msg}), 403
    abort(403, description=msg)


def _format_todo_settings_saved_msg(saved: dict[str, bool]) -> str:
    sup = bool(saved.get("todo_for_supervisor"))
    store = bool(saved.get("todo_for_store"))
    if sup and store:
        return "已保存飞书待办配置：给督导创建待办、给门店联络人创建待办"
    if sup:
        return "已保存飞书待办配置：仅给督导创建待办"
    if store:
        return "已保存飞书待办配置：仅给门店联络人创建待办"
    return "已保存飞书待办配置：暂不创建飞书待办（仅发送飞书卡片提醒）"


@app.route("/contacts")
def contacts_page():
    from directory_sync import build_staff_directory, load_directory, load_sync_state, national_rows_for_page
    from match_and_notify import load_todo_settings

    directory = load_directory()
    store_list = []
    for store in directory.get("stores") or []:
        manager = store.get("service_manager") or {}
        supervisor = store.get("supervisor") or {}
        store_list.append(
            {
                "code": store.get("code") or "",
                "name": store.get("name") or "",
                "region": store.get("region") or "",
                "supervisor": supervisor.get("name") or "",
                "manager": manager.get("name") or "",
                "manager_ok": bool(manager.get("open_id") or manager.get("phone")),
            }
        )
    store_list.sort(key=lambda item: (item["region"], item["code"]))
    return render_template(
        "contacts.html",
        store_list=store_list,
        national_list=national_rows_for_page(),
        staff_options=build_staff_directory(directory),
        sync_state=load_sync_state(),
        todo_settings=load_todo_settings(),
        can_edit_todo_settings=_can_edit_todo_settings(),
        sync_ok=request.args.get("sync_ok") == "1",
        sync_message=mask_sensitive_text(request.args.get("sync_msg", "")),
    )


@app.route("/contacts/todo-settings", methods=["POST"])
def contacts_todo_settings():
    denied = _require_todo_admin(as_json=False)
    if denied is not None:
        return denied
    from match_and_notify import save_todo_settings

    saved = save_todo_settings(
        {
            "todo_for_supervisor": bool(request.form.get("todo_for_supervisor")),
            "todo_for_store": bool(request.form.get("todo_for_store")),
        }
    )
    _sync_vip_notify_store_from_todo_flags(saved)
    return redirect("/notifications?todo_saved=1", code=303)


@app.route("/api/todo-settings", methods=["GET", "POST"])
def api_todo_settings():
    from match_and_notify import load_todo_settings, save_todo_settings

    if request.method == "GET":
        return jsonify({"ok": True, **load_todo_settings()})

    denied = _require_todo_admin(as_json=True)
    if denied is not None:
        return denied
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "bad_request", "message": "请求参数格式不正确"}), 400
    current = load_todo_settings()
    merged = {
        "todo_for_supervisor": payload.get("todo_for_supervisor", current["todo_for_supervisor"]),
        "todo_for_store": payload.get("todo_for_store", current["todo_for_store"]),
    }
    saved = save_todo_settings(merged)
    _sync_vip_notify_store_from_todo_flags(saved)
    return jsonify({"ok": True, **saved})


@app.route("/contacts/sync", methods=["POST"])
def contacts_sync():
    from directory_sync import sync_directory

    try:
        result = sync_directory()
        msg = f"同步成功：门店 {result.get('store_count', 0)} 家，区域 {result.get('region_count', 0)} 个"
        return redirect(url_for("contacts_page", sync_ok="1", sync_msg=msg))
    except Exception as exc:
        return redirect(url_for("contacts_page", sync_ok="0", sync_msg=f"同步失败：{exc}"))


@app.route("/api/contacts/national", methods=["GET", "POST"])
def api_contacts_national():
    from directory_sync import build_staff_directory, national_rows_for_page, upsert_national_recipient

    if request.method == "GET":
        return jsonify(
            {
                "ok": True,
                "items": national_rows_for_page(),
                "staff_options": build_staff_directory(),
                "can_edit": _can_edit_todo_settings(),
            }
        )

    denied = _require_todo_admin(as_json=True)
    if denied is not None:
        return denied
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "请求参数格式不正确"}), 400
    ok, err = upsert_national_recipient(
        name=str(payload.get("name") or ""),
        levels=payload.get("levels") if isinstance(payload.get("levels"), list) else [],
        orig_name=str(payload.get("orig_name") or ""),
        orig_open_id=str(payload.get("orig_open_id") or ""),
        open_id=str(payload.get("open_id") or ""),
        phone=str(payload.get("phone") or ""),
    )
    if not ok:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "items": national_rows_for_page()})


@app.route("/api/contacts/national/delete", methods=["POST"])
def api_contacts_national_delete():
    from directory_sync import delete_national_recipient, national_rows_for_page

    denied = _require_todo_admin(as_json=True)
    if denied is not None:
        return denied
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    open_id = str(payload.get("open_id") or "").strip()
    if not name and not open_id:
        return jsonify({"ok": False, "error": "未指定要删除的收件人"}), 400
    delete_national_recipient(name=name, open_id=open_id)
    return jsonify({"ok": True, "items": national_rows_for_page()})


@app.route("/contacts/national/add", methods=["POST"])
def contacts_national_add():
    denied = _require_todo_admin(as_json=False)
    if denied is not None:
        return denied
    from directory_sync import upsert_national_recipient

    ok, _ = upsert_national_recipient(
        name=str(request.form.get("name") or ""),
        levels=request.form.getlist("levels"),
        orig_name=str(request.form.get("orig_name") or ""),
        orig_open_id=str(request.form.get("orig_open_id") or ""),
        open_id=str(request.form.get("open_id") or ""),
        phone=str(request.form.get("phone") or ""),
    )
    if ok:
        return redirect(url_for("contacts_page", sync_ok="1", sync_msg="已保存全国收件人"))
    return redirect(url_for("contacts_page"))


@app.route("/contacts/national/delete", methods=["POST"])
def contacts_national_delete():
    denied = _require_todo_admin(as_json=False)
    if denied is not None:
        return denied
    from directory_sync import delete_national_recipient

    delete_national_recipient(
        name=str(request.form.get("name") or ""),
        open_id=str(request.form.get("open_id") or ""),
        phone=str(request.form.get("phone") or ""),
    )
    return redirect(url_for("contacts_page", sync_ok="1", sync_msg="已删除全国收件人"))


@app.route("/api/status")
def api_status():
    return jsonify({"ok": True, **_vip_status_payload()})


# ── 飞书卡片回传（督导闭环）────────────────────────────────
def _feishu_verification_token() -> str:
    return (os.getenv("FEISHU_VERIFICATION_TOKEN") or "").strip()


def _feishu_encrypt_key() -> str:
    return (os.getenv("FEISHU_ENCRYPT_KEY") or "").strip()


def _decrypt_feishu_encrypt(encrypt_b64: str, encrypt_key: str) -> dict:
    import base64
    import hashlib

    from Crypto.Cipher import AES

    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    raw = base64.b64decode(encrypt_b64)
    iv, ciphertext = raw[:16], raw[16:]
    plain = AES.new(key, AES.MODE_CBC, iv).decrypt(ciphertext)
    pad = plain[-1]
    if isinstance(pad, int) and 1 <= pad <= 16:
        plain = plain[:-pad]
    return json.loads(plain.decode("utf-8"))


def _maybe_decrypt_feishu_body(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8") or "{}")
    encrypt = data.get("encrypt")
    if not encrypt:
        return data
    key = _feishu_encrypt_key()
    if not key:
        raise RuntimeError("收到加密回调但未配置 FEISHU_ENCRYPT_KEY")
    return _decrypt_feishu_encrypt(encrypt, key)


_card_callback_seen: dict[str, float] = {}
_card_callback_lock = threading.Lock()


def _card_callback_should_skip(record_id: str) -> bool:
    now = time.time()
    with _card_callback_lock:
        expired = [k for k, ts in _card_callback_seen.items() if now - ts > 60]
        for k in expired:
            _card_callback_seen.pop(k, None)
        prev = _card_callback_seen.get(record_id)
        if prev is not None and now - prev < 3:
            return True
        _card_callback_seen[record_id] = now
        return False


def _async_mark_store_reminded(
    record_id: str,
    *,
    open_id: str,
    message_id: str,
    card: dict,
    task_code: str = "",
) -> None:
    try:
        from feishu_client import patch_card_message
        from tracking_bitable import mark_store_reminded

        mark_store_reminded(record_id, confirmer_open_id=open_id)
        if message_id:
            try:
                patch_card_message(message_id, card)
            except Exception as exc:
                print(f"[feishu-card] async patch failed: {exc}")
    except Exception as exc:
        print(f"[feishu-card] async mark failed: {exc}")

    try:
        from match_and_notify import complete_todos_for_confirmation

        complete_todos_for_confirmation(
            task_code=task_code,
            record_id=record_id,
            confirmer_open_id=open_id,
        )
    except Exception as exc:
        print(f"[feishu-card] async todo complete failed: {exc}")


@app.route("/feishu/card", methods=["GET", "POST"])
def feishu_card_callback():
    if request.method == "GET":
        return jsonify({"ok": True, "service": "vip-alert-card-callback"})

    raw = request.get_data()
    try:
        body = _maybe_decrypt_feishu_body(raw)
    except Exception as exc:
        print(f"[feishu-card] parse/decrypt failed: {exc}")
        return jsonify({"error": f"invalid body: {exc}"}), 400

    if body.get("type") == "url_verification" or (
        body.get("challenge") and not body.get("action") and not body.get("event")
    ):
        challenge = body.get("challenge") or ""
        expected = _feishu_verification_token()
        token = (
            (body.get("token") or "").strip()
            or str((body.get("header") or {}).get("token") or "").strip()
        )
        if expected and token and token != expected:
            return jsonify({"error": "invalid verification token"}), 403
        return jsonify({"challenge": challenge})

    event = body.get("event") if isinstance(body.get("event"), dict) else {}
    header = body.get("header") if isinstance(body.get("header"), dict) else {}

    expected = _feishu_verification_token()
    token = (body.get("token") or "").strip() or str(header.get("token") or "").strip()
    if expected and token and token != expected:
        if not str(token).startswith("c-"):
            return jsonify({"error": "invalid token"}), 403

    action = body.get("action") if isinstance(body.get("action"), dict) else {}
    if not action and isinstance(event.get("action"), dict):
        action = event.get("action") or {}

    value = action.get("value")
    if value is None:
        value = {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            value = {"raw": value}
    if not isinstance(value, dict):
        value = {}

    action_name = str(
        value.get("action") or value.get("Action") or action.get("name") or ""
    ).strip()
    record_id = str(value.get("record_id") or value.get("recordId") or "").strip()

    if action_name != "store_reminded" or not record_id:
        return jsonify({"toast": {"type": "error", "content": "未知操作"}})

    open_id = (
        body.get("open_id")
        or (body.get("operator") or {}).get("open_id")
        or (event.get("operator") or {}).get("open_id")
        or ""
    )
    open_id = str(open_id).strip()

    ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
    message_id = str(ctx.get("open_message_id") or body.get("open_message_id") or "").strip()

    from feishu_client import build_vip_alert_card

    confirmed_at = beijing_strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "task_code": value.get("task_code") or "",
        "vin": value.get("vin") or "",
        "name": value.get("name") or "",
        "store_name": value.get("store_name") or "",
        "region": value.get("region") or "",
    }
    card = build_vip_alert_card(
        payload,
        role="supervisor",
        tracking_record_id=record_id,
        confirmed=True,
        confirmed_at=confirmed_at,
    )

    if not _card_callback_should_skip(record_id):
        threading.Thread(
            target=_async_mark_store_reminded,
            kwargs={
                "record_id": record_id,
                "open_id": open_id,
                "message_id": message_id,
                "card": card,
                "task_code": str(payload.get("task_code") or ""),
            },
            daemon=True,
        ).start()

    toast = {"type": "success", "content": "已记录：已提醒门店"}
    if body.get("schema") == "2.0" or header.get("event_type") == "card.action.trigger":
        return jsonify({"toast": toast, "card": {"type": "raw", "data": card}})
    return jsonify(card)


# ── VIP 任务 ────────────────────────────────────────────────
_task_state: dict[str, Any] = {
    "running": False,
    "last_result": None,
    "last_error": None,
    "scheduler_thread": None,
    "scheduler_stop": False,
    "scheduler_running": False,
}


def _sanitize_ui_error(raw: Any) -> str | None:
    if not raw:
        return None
    text = mask_sensitive_text(str(raw))
    for src, dst in (
        ("Playwright", "浏览器"),
        ("playwright", "浏览器"),
        ("Chromium", "内置浏览器"),
        ("chromium", "内置浏览器"),
        ("SQLite", "数据存储"),
        ("sqlite3", "数据存储"),
        ("JSON", "结构化数据"),
        (".json", ""),
        ("爬虫", "同步程序"),
        ("爬取", "同步"),
        ("数据中台", "数据服务"),
        ("CDP", "会话"),
    ):
        text = text.replace(src, dst)
    return text


def _run_in_thread(fn, *args, **kwargs) -> None:
    def _wrapper():
        _task_state["running"] = True
        _task_state["last_error"] = None
        try:
            result = fn(*args, **kwargs)
            _task_state["last_result"] = result
        except Exception as exc:
            clean = _sanitize_ui_error(exc) or "执行失败"
            _task_state["last_error"] = clean
            _task_state["last_result"] = {"ok": False, "error": clean}
        finally:
            _task_state["running"] = False

    threading.Thread(target=_wrapper, daemon=True).start()


def _vip_status_payload() -> dict[str, Any]:
    sync_state: dict[str, Any] = {}
    sync_path = RUNTIME_DIR / "bitable-sync-state.json"
    if sync_path.exists():
        try:
            sync_state = json.loads(sync_path.read_text(encoding="utf-8"))
        except Exception:
            sync_state = {}
    vip_cache = PLUGIN_ROOT / "data" / "vip_cache.json"
    sent = PLUGIN_ROOT / "data" / "sent_tasks.json"
    vip_count = 0
    sent_count = 0
    if vip_cache.exists():
        try:
            vip_count = int(json.loads(vip_cache.read_text(encoding="utf-8")).get("count") or 0)
        except Exception:
            pass
    if sent.exists():
        try:
            sent_count = len(json.loads(sent.read_text(encoding="utf-8")).get("tasks") or {})
        except Exception:
            pass
    hub = get_hub_status()
    return {
        "task_running": _task_state["running"],
        "scheduler_running": _task_state["scheduler_running"],
        "last_error": _sanitize_ui_error(_task_state["last_error"]),
        "last_result": mask_sensitive_obj(
            _task_state["last_result"],
            skip_keys=("url", "href", "vehicle_url", "owner_url", "action_url"),
        ),
        "sync_state": mask_sensitive_obj(
            sync_state,
            skip_keys=("url", "href", "vip_cache", "recipients_list"),
        ),
        "vip_count": vip_count,
        "sent_count": sent_count,
        "dms_hub": hub,
        "latest_download": hub.get("synced_at") or "",
    }


@app.route("/api/vip/status")
def api_vip_status():
    return jsonify(_vip_status_payload())


@app.route("/api/vip/sync", methods=["POST"])
def api_vip_sync():
    if _task_state["running"]:
        return jsonify({"ok": False, "error": "已有任务在执行"}), 409

    def _job():
        from bitable_sync import sync_all
        from directory_sync import sync_directory

        vip = sync_all()
        try:
            vip["directory"] = sync_directory()
        except Exception as exc:
            vip["directory_error"] = str(exc)
        return vip

    _run_in_thread(_job)
    return jsonify({"ok": True, "message": "已开始同步名单"})


@app.route("/api/vip/pipeline", methods=["POST"])
def api_vip_pipeline():
    if _task_state["running"]:
        return jsonify({"ok": False, "error": "已有任务在执行"}), 409
    payload = request.json or {}
    skip_crawl = bool(payload.get("skip_crawl"))
    force_refresh = bool(payload.get("force_refresh"))
    dry_run = bool(payload.get("dry_run"))
    import_xlsx = str(payload.get("import_xlsx") or "").strip()
    test_phone = str(payload.get("test_phone") or "").strip()

    def _job():
        from pipeline import run_pipeline

        return run_pipeline(
            skip_crawl=skip_crawl,
            force_refresh=force_refresh,
            import_xlsx=import_xlsx or None,
            dry_run=dry_run,
            test_phone=test_phone or None,
        )

    _run_in_thread(_job)
    return jsonify({"ok": True, "message": "已开始匹配并发送提醒"})


@app.route("/api/vip/crawl", methods=["POST"])
def api_vip_crawl():
    if _task_state["running"]:
        return jsonify({"ok": False, "error": "已有任务在执行"}), 409

    def _job():
        data = fetch_maintenance_reminders(force_refresh=True)
        return {
            "ok": True,
            "synced_at": data.get("synced_at") or "",
            "record_count": data.get("record_count") or len(data.get("records") or []),
        }

    _run_in_thread(_job)
    return jsonify({"ok": True, "message": "已请求更新保养提醒数据"})


def _scheduler_loop() -> None:
    from bitable_sync import sync_all
    from directory_sync import sync_directory
    from pipeline import run_pipeline

    fired = {"00:00": False, "09:00": False}
    while not _task_state["scheduler_stop"]:
        hm = beijing_now().strftime("%H:%M")
        if hm == "00:00" and not fired["00:00"] and not _task_state["running"]:
            fired["00:00"] = True
            try:
                _task_state["running"] = True
                result = sync_all()
                try:
                    result["directory"] = sync_directory()
                except Exception as exc:
                    result["directory_error"] = str(exc)
                _task_state["last_result"] = result
            except Exception as exc:
                _task_state["last_error"] = str(exc)
            finally:
                _task_state["running"] = False
        elif hm != "00:00":
            fired["00:00"] = False

        if hm == "09:00" and not fired["09:00"] and not _task_state["running"]:
            fired["09:00"] = True
            try:
                _task_state["running"] = True
                _task_state["last_result"] = run_pipeline()
            except Exception as exc:
                _task_state["last_error"] = str(exc)
            finally:
                _task_state["running"] = False
        elif hm != "09:00":
            fired["09:00"] = False
        time.sleep(30)
    _task_state["scheduler_running"] = False


VIP_SCHEDULER_FLAG = RUNTIME_DIR / "vip-scheduler-enabled.json"


def _set_scheduler_enabled(enabled: bool) -> None:
    VIP_SCHEDULER_FLAG.parent.mkdir(parents=True, exist_ok=True)
    VIP_SCHEDULER_FLAG.write_text(
        json.dumps({"enabled": bool(enabled)}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _scheduler_was_enabled() -> bool:
    if not VIP_SCHEDULER_FLAG.exists():
        return False
    try:
        return bool(json.loads(VIP_SCHEDULER_FLAG.read_text(encoding="utf-8")).get("enabled"))
    except Exception:
        return False


def _start_vip_scheduler() -> bool:
    if _task_state["scheduler_running"]:
        return True
    _task_state["scheduler_stop"] = False
    _task_state["scheduler_running"] = True
    t = threading.Thread(target=_scheduler_loop, daemon=True)
    _task_state["scheduler_thread"] = t
    t.start()
    _set_scheduler_enabled(True)
    return True


@app.route("/api/vip/scheduler/start", methods=["POST"])
def api_vip_scheduler_start():
    if _task_state["scheduler_running"]:
        return jsonify({"ok": True, "message": "定时等候已在运行"})
    _start_vip_scheduler()
    return jsonify({"ok": True, "message": "已启动定时等候（00:00 / 09:00）"})


@app.route("/api/vip/scheduler/stop", methods=["POST"])
def api_vip_scheduler_stop():
    _task_state["scheduler_stop"] = True
    _task_state["scheduler_running"] = False
    _set_scheduler_enabled(False)
    return jsonify({"ok": True, "message": "已停止定时等候"})


# ── HeroClaw 通知管理统一模块 ──────────────────────────────────
_syncing_vip_config = threading.local()


def _in_vip_config_sync() -> bool:
    return bool(getattr(_syncing_vip_config, "active", False))


def _vip_notify_actor() -> str:
    sess = getattr(g, "mhero_session", None)
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        raw = str(getattr(sess, "display", "") or getattr(sess, "name", "") or "").strip()
        if raw:
            try:
                from directory_sync import resolve_person_name

                resolved = resolve_person_name(phone=raw, name=raw)
                return resolved or mask_sensitive_text(raw)
            except Exception:  # noqa: BLE001
                return mask_sensitive_text(raw)
    return "管理员"


def _sync_vip_todo_settings(_rules: list[dict]) -> None:
    if _vip_notify_store is None or _in_vip_config_sync():
        return
    _syncing_vip_config.active = True
    try:
        from match_and_notify import save_todo_settings

        save_todo_settings(_vip_notify_store.derive_todo_flags("vip_task_matched"))
    finally:
        _syncing_vip_config.active = False


def _sync_vip_notify_store_from_todo_flags(flags: dict[str, bool]) -> None:
    if _vip_notify_store is None or _in_vip_config_sync():
        return
    rules = _vip_notify_store.list_rules()
    target = next((r for r in rules if r.get("id") == "vip_maintenance_due"), None) or next(
        (r for r in rules if r.get("trigger_type") == "vip_task_matched"), None
    )
    if target is None:
        return
    updated = dict(target)
    sup = bool(flags.get("todo_for_supervisor"))
    store_flag = bool(flags.get("todo_for_store"))
    roles = [r for r in (updated.get("recipient_roles") or []) if r not in ("supervisor", "national", "admin", "store")]
    if store_flag:
        roles.append("store")
    if sup:
        roles.extend(["supervisor", "national"])
    if sup or store_flag:
        cur_mode = str(updated.get("delivery_mode") or "both")
        updated["delivery_mode"] = "todo" if cur_mode == "todo" else "both"
        updated["recipient_roles"] = roles
    else:
        updated["delivery_mode"] = "notify"
        if not updated.get("recipient_roles"):
            updated["recipient_roles"] = ["supervisor", "national"]
    _syncing_vip_config.active = True
    try:
        _vip_notify_store.upsert_rule(updated, actor=_vip_notify_actor())
    finally:
        _syncing_vip_config.active = False


def _render_vip_contacts_linkage_card() -> str:
    """在统一「通知管理」页面展示门店联系人、全国收件人级别与执行节奏联动信息。"""
    from directory_sync import load_directory, national_rows_for_page

    store_count = 0
    try:
        directory = load_directory()
        store_count = len(directory.get("stores") or [])
    except Exception:
        store_count = 0

    nat_rows = []
    try:
        nat_rows = national_rows_for_page()
    except Exception:
        nat_rows = []

    if nat_rows:
        chips = []
        for row in nat_rows:
            rname = str(row.get("name") or "全国收件人").strip()
            lv_list = row.get("levels") or []
            lv_txt = "、".join(str(x) for x in lv_list if str(x).strip()) if lv_list else "全部级别"
            chips.append(f'<span class="hc-tag hc-tag-role">{escape(rname)}（{escape(lv_txt)}）</span>')
        nat_html = f"全国收件人（{len(nat_rows)} 人）：{''.join(chips)}"
    else:
        nat_html = '<span class="muted">暂未配置全国收件人</span>'

    return f"""
<style>
.vip-link-card {{
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2xl, 16px);
  padding: 16px 20px;
  display: flex; flex-direction: column; gap: 10px;
}}
.vip-link-head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }}
.vip-link-title {{ margin: 0; font-size: 15px; font-weight: 600; color: var(--color-text-primary, #0a0a0a); }}
.vip-link-meta {{ font-size: 13px; color: var(--color-text-secondary, #525252); line-height: 1.55; }}
.vip-link-nat {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 13px; color: var(--color-text-primary, #171717); }}
</style>
<section class="vip-link-card" id="vip-contacts-linkage-card">
  <div class="vip-link-head">
    <h2 class="vip-link-title">收件目录</h2>
    <a class="ant-btn ant-btn-sm" href="/contacts">管理门店联系人与全国收件人</a>
  </div>
  <div class="vip-link-nat">
    <span class="hc-tag hc-tag-role">门店 {store_count} 家</span>
    <span class="hc-tag hc-tag-role">每日 00:00 / 09:00</span>
    {nat_html}
  </div>
</section>
"""


try:
    from mhero_auth.heroclaw import NotifyConfigStore as _HCNotifyStore
    from mhero_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

    _vip_notify_store = _HCNotifyStore(
        "vip",
        PLUGIN_ROOT / "data" / "heroclaw_notify_rules.json",
        on_change=_sync_vip_todo_settings,
    )
    _vip_reg_params = inspect.signature(_hc_register_routes).parameters
    if "extra_top_html_fn" in _vip_reg_params:
        _hc_register_routes(
            app,
            _vip_notify_store,
            render_page=lambda panel_html: render_template(
                "notifications.html",
                panel_html=panel_html,
                extra_top_html="",
                extra_top_embedded=True,
            ),
            can_edit_fn=_can_edit_todo_settings,
            actor_fn=_vip_notify_actor,
            extra_top_html_fn=_render_vip_contacts_linkage_card,
        )
    else:
        _hc_register_routes(
            app,
            _vip_notify_store,
            render_page=lambda panel_html: render_template(
                "notifications.html",
                panel_html=panel_html,
                extra_top_html=_render_vip_contacts_linkage_card(),
                extra_top_embedded=False,
            ),
            can_edit_fn=_can_edit_todo_settings,
            actor_fn=_vip_notify_actor,
        )
except ImportError:  # pragma: no cover
    _vip_notify_store = None


def main() -> int:
    parser = argparse.ArgumentParser(description="VIP 保养提醒 Web 控制台")
    default_port = int(os.getenv("CONSOLE_PORT") or "9002")
    parser.add_argument("--host", default=os.getenv("CONSOLE_HOST") or "127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    args = parser.parse_args()

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    if _scheduler_was_enabled():
        _start_vip_scheduler()
        print("VIP scheduler restored (00:00 / 09:00)")
    print(f"VIP 保养提醒控制台: http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
