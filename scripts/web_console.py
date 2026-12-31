#!/usr/bin/env python3
"""VIP 保养提醒 Web 控制台（端口 9002）—— 从 DMS 数据同步控制台读取保养任务并执行匹配提醒。"""

from __future__ import annotations

import argparse
from html import escape
import inspect
import json
import os
import sqlite3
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
    read_role="supervisor",
    write_role="admin",
    user_get_paths=["/", "/api/vip/status", "/api/status"],
    admin_paths=[
        "/notifications",
        "/notifications/*",
        "/api/notifications/*",
        "/api/todo-settings",
        "/contacts/todo-settings",
        "/rules",
        "/rules/*",
        "/api/contacts/national",
        "/api/contacts/national/*",
        "/contacts/national/*",
    ],
    supervisor_write_paths=[
        "/api/contacts/store",
        "/api/contacts/store/*",
    ],
    public_paths=["/feishu/card"],
    public_get_paths=["/healthz", "/ds/brand/*", "/favicon.ico"],
    userbar=True,
)


_VALID_ROLES = frozenset({"admin", "readonly_admin", "supervisor", "store", "user"})


def _current_session():
    return getattr(g, "mhero_session", None)


def _effective_role() -> str:
    sess = _current_session()
    if sess is None:
        auth = app.extensions.get("mhero_auth")
        if auth is not None and auth.effective_mode() == "on":
            return "user"
        dev_role = (os.getenv("VIP_DEV_ROLE") or "admin").strip().lower()
        return dev_role if dev_role in _VALID_ROLES else "admin"
    if getattr(sess, "via", "") == "auth-off":
        dev_role = (os.getenv("VIP_DEV_ROLE") or "admin").strip().lower()
        return dev_role if dev_role in _VALID_ROLES else "admin"
    role = str(getattr(sess, "role", "") or "user").strip().lower()
    return role if role in _VALID_ROLES else "user"


def _session_store_codes() -> tuple[str, ...]:
    sess = _current_session()
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        raw = getattr(sess, "store_codes", ()) or ()
        return tuple(dict.fromkeys(str(c).strip().upper() for c in raw if str(c).strip()))
    env_raw = (os.getenv("VIP_DEV_STORE_CODES") or "").strip()
    if not env_raw:
        return ()
    return tuple(dict.fromkeys(x.strip().upper() for x in env_raw.split(",") if x.strip()))


def _can_read_store(
    store_code: str | None,
    store_name: str | None = "",
    *,
    local_by_code: dict[str, dict[str, Any]] | None = None,
    local_by_name: dict[str, dict[str, Any]] | None = None,
) -> bool:
    role = _effective_role()
    if role in ("admin", "readonly_admin", "supervisor"):
        return True
    if role != "store":
        return False
    allowed = set(_session_store_codes())
    if not allowed:
        return False
    raw_c = str(store_code or "").strip().upper()
    if raw_c and raw_c in allowed:
        return True
    sess = _current_session()
    if sess is not None and getattr(sess, "via", "") != "auth-off" and hasattr(sess, "can_read_store"):
        if raw_c and sess.can_read_store(raw_c):
            return True
        if store_name and sess.can_read_store(store_name):
            return True
    canon_c, _ = _resolve_store_ref(
        store_code,
        store_name,
        local_by_code=local_by_code,
        local_by_name=local_by_name,
    )
    return bool(canon_c and canon_c in allowed)


def _deny_forbidden(*, as_json: bool = False, message: str = "权限不足"):
    if as_json:
        return jsonify({"ok": False, "error": "forbidden", "message": message}), 403
    abort(403, description=message)


def _require_roles(allowed_roles: tuple[str, ...], *, as_json: bool = False, message: str = "权限不足"):
    if _effective_role() in allowed_roles:
        return None
    return _deny_forbidden(as_json=as_json, message=message)


def _nav_permissions() -> dict[str, bool]:
    role = _effective_role()
    return {
        "is_admin": role == "admin",
        "is_readonly_admin": role == "readonly_admin",
        "is_supervisor": role == "supervisor",
        "is_store": role == "store",
        "is_user": role == "user",
        "can_write_global": role == "admin",
        "can_view_config": role in ("admin", "readonly_admin"),
        "can_view_details": role in ("admin", "readonly_admin", "supervisor", "store"),
        "show_contacts": role in ("admin", "readonly_admin", "supervisor"),
        "show_notifications": role in ("admin", "readonly_admin"),
    }


@app.before_request
def _enforce_role_guards():
    path = request.path
    if path in ("/healthz", "/favicon.ico", "/feishu/card") or path.startswith(("/ds/", "/_auth/")):
        return None
    role = _effective_role()
    safe = request.method in ("GET", "HEAD", "OPTIONS")
    wants_json = path.startswith("/api/")
    if path in ("/notifications", "/rules") or path.startswith(("/notifications/", "/api/notifications/", "/rules/")):
        if role not in ("admin", "readonly_admin"):
            return _deny_forbidden(as_json=wants_json, message="仅管理员可访问通知管理")
        if not safe and role != "admin":
            return _deny_forbidden(as_json=wants_json, message="仅管理员可修改通知配置")
    return None


@app.context_processor
def _inject_vip_template_vars():
    return {
        "user_role": _effective_role(),
        "nav_perms": _nav_permissions(),
    }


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


_STORE_SYSTEM_ROUTES = (
    ("groups", "门店总档案", "总档案", "/segments/stores/{code}", 9016),
    ("contacts", "猛士联络人", "联络人", "/contacts/stores/{code}", 9015),
    ("cleaner", "企业微信管理", "企业微信", "/timeout/stores/{code}", 5001),
    ("report", "区域报表", "区域报表", "/report/stores/{code}", 9013),
    ("nss", "NSS 问卷提醒", "NSS 回访", "/nss/stores/{code}", 9005),
    ("accident", "事故车提醒", "事故车", "/accident/stores/{code}", 9000),
    ("vip", "VIP 保养提醒", "VIP 保养", "/vip/stores/{code}", 9002),
)


def _extract_host_name(host_header: str = "") -> str:
    raw = str(host_header or "").split(",")[0].strip()
    if not raw:
        return ""
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    raw = raw.split("/")[0].strip()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end].lower() if end > 0 else raw.lower()
    return raw.split(":")[0].strip().lower()


def _fallback_store_profile_url(
    store_code: str | None,
    *,
    system: str = "groups",
    host_header: str = "",
) -> str:
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    quoted = quote(code, safe="")
    route = next((r for r in _STORE_SYSTEM_ROUTES if r[0] == system), _STORE_SYSTEM_ROUTES[0])
    _, _, _, path_tpl, port = route
    host = _extract_host_name(host_header)
    if host in ("127.0.0.1", "localhost", "testserver", "::1"):
        env_key = f"MHERO_{system.upper()}_URL"
        env_url = (os.getenv(env_key) or "").strip().rstrip("/")
        if env_url and env_url.lower() not in ("0", "false", "off", "no", "none"):
            if env_url.endswith("/api/v1/export"):
                env_url = env_url[: -len("/api/v1/export")].rstrip("/")
            return f"{env_url}/stores/{quoted}"
        return f"http://127.0.0.1:{port}/stores/{quoted}"
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    return f"{base or 'https://sso-after-sales.m-hero.com'}{path_tpl.format(code=quoted)}"


def _store_profile_url(
    store_code: str | None,
    *,
    system: str = "groups",
    host_header: str = "",
) -> str:
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    try:
        from mhero_auth.store_groups import store_profile_url as _shared_surl

        val = str(_shared_surl(code, system=system, host_header=host_header) or "")
        if val:
            return val
    except Exception:  # noqa: BLE001
        pass
    return _fallback_store_profile_url(code, system=system, host_header=host_header)


def _build_store_cross_links(
    store_code: str | None,
    *,
    current_system: str = "vip",
    host_header: str = "",
) -> list[dict[str, Any]]:
    code = str(store_code or "").strip().upper()
    if not code:
        return []
    try:
        from mhero_auth.store_groups import build_store_cross_links as _shared_links

        links = _shared_links(code, current_system=current_system, host_header=host_header)
        if isinstance(links, list) and links:
            return links
    except Exception:  # noqa: BLE001
        pass
    return [
        {
            "id": sys_id,
            "label": label,
            "short_label": short_label,
            "url": _fallback_store_profile_url(code, system=sys_id, host_header=host_header),
            "active": sys_id == current_system,
        }
        for sys_id, label, short_label, _, _ in _STORE_SYSTEM_ROUTES
    ]


def _lookup_store_detail(store_code: str | None, *, host_header: str = "") -> dict[str, Any]:
    code = str(store_code or "").strip().upper()
    if not code:
        return {}
    try:
        from mhero_auth.store_groups import lookup_store_detail as _shared_detail

        detail = _shared_detail(code, host_header=host_header)
        if isinstance(detail, dict) and detail.get("found"):
            return detail
    except Exception:  # noqa: BLE001
        pass
    try:
        from mhero_auth.store_groups import resolve_store as _shared_resolve

        res = _shared_resolve(code)
        if isinstance(res, dict) and res.get("status") == "mapped" and res.get("code"):
            out = dict(res)
            out["found"] = True
            return out
    except Exception:  # noqa: BLE001
        pass
    return {}


def _build_local_directory_indexes(directory: dict[str, Any] | None) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_code: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    stores = (directory or {}).get("stores") if isinstance(directory, dict) else []
    if not isinstance(stores, list):
        return by_code, by_name
    for store in stores:
        if not isinstance(store, dict):
            continue
        code = str(store.get("code") or "").strip().upper()
        if not code:
            continue
        rec = {**store, "code": code}
        by_code[code] = rec
        name = str(store.get("name") or "").strip()
        if name:
            by_name[name] = rec
            by_name["".join(name.split())] = rec
        for alias in store.get("aliases") or []:
            al = str(alias or "").strip()
            if al:
                by_name.setdefault(al, rec)
                by_name.setdefault("".join(al.split()), rec)
    return by_code, by_name


def _resolve_store_ref(
    store_code: str | None = "",
    store_name: str | None = "",
    *,
    local_by_code: dict[str, dict[str, Any]] | None = None,
    local_by_name: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, str]:
    raw_code = str(store_code or "").strip()
    raw_name = str(store_name or "").strip()
    if not raw_code and not raw_name:
        return "", ""

    try:
        from mhero_auth import store_groups as _sg

        if _sg.is_available():
            res = None
            if raw_code:
                res = _sg.resolve_store(raw_code)
            if (res is None or res.get("status") != "mapped") and raw_name:
                name_res = _sg.resolve_store(raw_name)
                if name_res is not None and (name_res.get("status") == "mapped" or res is None):
                    res = name_res
            if isinstance(res, dict):
                status = str(res.get("status") or "").strip()
                if status == "non_store":
                    return "", raw_name
                if status == "mapped" and res.get("code"):
                    return str(res["code"]).strip().upper(), str(res.get("name") or raw_name).strip()
    except Exception:  # noqa: BLE001
        pass

    c_upper = raw_code.upper()
    if local_by_code and c_upper and c_upper in local_by_code:
        st = local_by_code[c_upper]
        return c_upper, str(st.get("name") or raw_name).strip()
    if local_by_name and raw_name:
        st = local_by_name.get(raw_name) or local_by_name.get("".join(raw_name.split()))
        if st and st.get("code"):
            return str(st["code"]).strip().upper(), str(st.get("name") or raw_name).strip()
    if c_upper:
        return c_upper, raw_name
    return "", raw_name


def _local_store_href(store_code: str | None) -> str:
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    return f"/stores/{quote(code, safe='')}"


def _vip_api_store_url(store_code: str | None, *, host_header: str = "") -> str:
    """为 JSON API 返回适配当前网关前缀的单店直链（避免 Nginx 不重写 JSON 中 `/stores/`）。"""
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    quoted = quote(code, safe="")
    try:
        prefix = str(request.headers.get("X-Forwarded-Prefix") or "").strip().rstrip("/")
    except RuntimeError:
        prefix = ""
    if prefix:
        if not prefix.startswith("/"):
            prefix = f"/{prefix}"
        return f"{prefix}/stores/{quoted}"
    host = _extract_host_name(host_header)
    if host and host not in ("127.0.0.1", "localhost", "testserver", "::1"):
        return f"/vip/stores/{quoted}"
    return f"/stores/{quoted}"


def _extract_manager_names(local_store: dict[str, Any] | None, detail: dict[str, Any] | None = None) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    if isinstance(local_store, dict):
        mgrs = list(local_store.get("service_managers") or [])
        if isinstance(local_store.get("service_manager"), dict):
            mgrs.append(local_store["service_manager"])
        for m in mgrs:
            if not isinstance(m, dict):
                continue
            nm = mask_sensitive_text(str(m.get("name") or "").strip())
            if nm and nm not in seen:
                seen.add(nm)
                names.append(nm)
    if not names and isinstance(detail, dict):
        raw_list = detail.get("service_manager_names") or detail.get("service_managers") or []
        if isinstance(raw_list, list):
            for item in raw_list:
                nm_raw = item.get("name") if isinstance(item, dict) else item
                nm = mask_sensitive_text(str(nm_raw or "").strip())
                if nm and nm not in seen:
                    seen.add(nm)
                    names.append(nm)
    return names


def _lookup_store_vip_vehicles(
    match_codes: set[str],
    vip_cache: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """只读查询归属本店的 VIP 车辆 VIN 映射（基于 store_groups.sqlite3，无库静默降级）。"""
    if not match_codes or not vip_cache:
        return {}
    if os.getenv("MHERO_GROUPS_DISABLE", "").strip().lower() in ("1", "true", "yes", "on"):
        return {}
    env_db = os.getenv("MHERO_GROUPS_DB_PATH", "").strip()
    db_path = Path(env_db).expanduser() if env_db else Path("/home/ubuntu/m-hero-run/data/store-groups/store_groups.sqlite3")
    try:
        if not db_path.is_file():
            return {}
    except OSError:
        return {}

    codes = sorted({c.strip().upper() for c in match_codes if str(c or "").strip()})
    if not codes:
        return {}

    out: dict[str, dict[str, Any]] = {}
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        va_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(vehicle_attribution)").fetchall()}
        if "vin" not in va_cols:
            return {}
        conds = []
        params: list[str] = []
        ph = ",".join("?" for _ in codes)
        if "target_code" in va_cols:
            conds.append(f"UPPER(target_code) IN ({ph})")
            params.extend(codes)
        if "own_store_code" in va_cols:
            conds.append(f"UPPER(own_store_code) IN ({ph})")
            params.extend(codes)
        if not conds:
            return {}
        rows = conn.execute(
            f"SELECT vin FROM vehicle_attribution WHERE {' OR '.join(conds)}",
            params,
        ).fetchall()
        for row in rows:
            vin_u = str(row["vin"] or "").strip().upper()
            if vin_u and vin_u in vip_cache:
                out[vin_u] = vip_cache[vin_u]
    except (sqlite3.Error, OSError):
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return out


def _load_vip_reminder_rows(
    *,
    host_header: str = "",
    limit: int = 100,
    store_codes: set[str] | None = None,
    directory: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """汇总当前待跟进及最近已提醒的 VIP 保养车辆与车主明细，并补齐人/车/门店专属档案直链。"""
    from bitable_sync import load_vip_cache
    from directory_sync import load_directory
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
    if directory is None:
        try:
            directory = load_directory()
        except Exception:  # noqa: BLE001
            directory = {}
    local_by_code, local_by_name = _build_local_directory_indexes(directory)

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
                    "store_code": str(item.get("store_code") or "").strip(),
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
                    "store_code": str(entry.get("store_code") or "").strip(),
                    "store_name": str(entry.get("store_name") or "").strip(),
                    "region": str(entry.get("region") or "").strip(),
                    "series": str(vip_info.get("series") or "").strip(),
                    "task_type": str(entry.get("task_type") or "保养提醒").strip(),
                    "due_at": str(entry.get("due_at") or "").strip(),
                    "sent_at": str(entry.get("sent_at") or "").strip(),
                    "sort_ts": str(entry.get("sent_at") or "").strip(),
                }
            )

    filter_codes = {str(c).strip().upper() for c in store_codes if str(c or "").strip()} if store_codes else None
    all_vins = [r["vin"] for r in raw_rows if r["vin"]]
    if filter_codes is None:
        pending_rows = [r for r in raw_rows if r["status"] == "pending"]
        sent_rows = [r for r in raw_rows if r["status"] == "sent"]
        pending_rows.sort(key=lambda r: (r["due_at"] or "9999-99-99", r["vin"]))
        sent_rows.sort(key=lambda r: r["sent_at"], reverse=True)
        ordered = (pending_rows + sent_rows)[: max(1, int(limit))]
        lookup_vins = [r["vin"] for r in ordered if r["vin"]]
    else:
        ordered = raw_rows
        lookup_vins = all_vins

    lookup = _lookup_vehicles_owners(vins=lookup_vins, host_header=host_header) if lookup_vins else {"by_vin": {}, "by_owner": {}}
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
        raw_sc = str(row.get("store_code") or vinfo.get("store_code") or "").strip()
        raw_sn = str(row.get("store_name") or vinfo.get("store_name") or "").strip()
        canon_code, canon_name = _resolve_store_ref(
            raw_sc,
            raw_sn,
            local_by_code=local_by_code,
            local_by_name=local_by_name,
        )
        if filter_codes is not None:
            raw_sc_u = raw_sc.upper()
            if canon_code not in filter_codes and raw_sc_u not in filter_codes:
                continue

        owner_name = mask_sensitive_text(archive_name or row["name"])
        store_name = mask_sensitive_text(canon_name or raw_sn)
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
                "store_code": canon_code,
                "store_name": store_name,
                "store_href": _local_store_href(canon_code),
                "store_url": _vip_api_store_url(canon_code, host_header=host_header),
                "region": mask_sensitive_text(row["region"]),
                "series": mask_sensitive_text(row["series"] or str(vinfo.get("series") or "").strip()),
                "task_type": mask_sensitive_text(row["task_type"]),
                "due_at": row["due_at"],
                "sent_at": row["sent_at"],
                "time_display": row["sent_at"] or row["due_at"] or "—",
            }
        )

    if filter_codes is not None:
        pending_items = [it for it in items if it["status"] == "pending"]
        sent_items = [it for it in items if it["status"] == "sent"]
        pending_items.sort(key=lambda r: (r["due_at"] or "9999-99-99", r["vin"]))
        sent_items.sort(key=lambda r: r["sent_at"], reverse=True)
        final_items = (pending_items + sent_items)[: max(1, int(limit))]
        return {
            "total": len(pending_items) + len(sent_items),
            "pending_count": len(pending_items),
            "sent_count": len(sent_items),
            "items": final_items,
        }

    return {
        "total": len(pending_rows) + len(sent_rows),
        "pending_count": len(pending_rows),
        "sent_count": len(sent_rows),
        "items": items,
    }


def _build_vip_summary_tables() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """为普通用户（user）构建全国/区域/门店级汇总统计，不含单客/单车 VIN 明细。"""
    all_data = _load_vip_reminder_rows(host_header=_entity_host_header(), limit=5000)
    reg_agg: dict[str, dict[str, Any]] = {}
    st_agg: dict[str, dict[str, Any]] = {}
    for row in all_data.get("items") or []:
        reg = str(row.get("region") or "未分区").strip() or "未分区"
        r_ent = reg_agg.setdefault(reg, {"region": reg, "pending": 0, "sent": 0, "total": 0})
        if row.get("status") == "pending":
            r_ent["pending"] += 1
        else:
            r_ent["sent"] += 1
        r_ent["total"] += 1

        sn = str(row.get("store_name") or row.get("store_code") or "未命名门店").strip()
        sk = str(row.get("store_code") or sn)
        s_ent = st_agg.setdefault(sk, {"store_name": sn, "region": reg, "pending": 0, "sent": 0, "total": 0})
        if row.get("status") == "pending":
            s_ent["pending"] += 1
        else:
            s_ent["sent"] += 1
        s_ent["total"] += 1
    regions = sorted(reg_agg.values(), key=lambda x: (-x["pending"], -x["total"], x["region"]))
    stores = sorted(st_agg.values(), key=lambda x: (-x["pending"], -x["total"], x["store_name"]))
    return regions, stores


@app.route("/")
def dashboard():
    role = _effective_role()
    hub_info = get_hub_status()
    host_hdr = _entity_host_header()

    if role == "user":
        summary_regions, summary_stores = _build_vip_summary_tables()
        return render_template(
            "dashboard.html",
            hub_info=hub_info,
            reminders=None,
            summary_regions=summary_regions,
            summary_stores=summary_stores,
            store_scope_empty=False,
        )

    if role == "store":
        allowed = set(_session_store_codes())
        if not allowed:
            return render_template(
                "dashboard.html",
                hub_info={**hub_info, "record_count": 0},
                reminders={"total": 0, "pending_count": 0, "sent_count": 0, "items": []},
                summary_regions=[],
                summary_stores=[],
                store_scope_empty=True,
            )
        reminders = _load_vip_reminder_rows(host_header=host_hdr, limit=100, store_codes=allowed)
        return render_template(
            "dashboard.html",
            hub_info={**hub_info, "record_count": reminders["total"]},
            reminders=reminders,
            summary_regions=[],
            summary_stores=[],
            store_scope_empty=False,
        )

    reminders = _load_vip_reminder_rows(host_header=host_hdr)
    return render_template(
        "dashboard.html",
        hub_info=hub_info,
        reminders=reminders,
        summary_regions=[],
        summary_stores=[],
        store_scope_empty=False,
    )


@app.route("/api/vip/reminders")
def api_vip_reminders():
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor", "store"),
        as_json=True,
        message="当前账号无权查看单客单车 VIP 明细",
    )
    if denied is not None:
        return denied
    role = _effective_role()
    host_hdr = _entity_host_header()
    if role == "store":
        allowed = set(_session_store_codes())
        if not allowed:
            return jsonify({"ok": True, "total": 0, "pending_count": 0, "sent_count": 0, "items": []})
        data = _load_vip_reminder_rows(host_header=host_hdr, store_codes=allowed)
        return jsonify({"ok": True, **data})
    data = _load_vip_reminder_rows(host_header=host_hdr)
    return jsonify({"ok": True, **data})


def _can_edit_todo_settings() -> bool:
    return _effective_role() == "admin"


def _require_todo_admin(*, as_json: bool = False):
    if _can_edit_todo_settings():
        return None
    msg = "权限不足：仅管理员可修改配置"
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
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor"),
        as_json=False,
        message="当前账号无权查看门店联系人",
    )
    if denied is not None:
        return denied
    from directory_sync import load_directory

    directory = load_directory()
    local_by_code, local_by_name = _build_local_directory_indexes(directory)
    store_list = []
    for store in directory.get("stores") or []:
        manager = store.get("service_manager") or {}
        supervisor = store.get("supervisor") or {}
        raw_code = str(store.get("code") or "").strip()
        raw_name = str(store.get("name") or "").strip()
        canon_code, canon_name = _resolve_store_ref(
            raw_code,
            raw_name,
            local_by_code=local_by_code,
            local_by_name=local_by_name,
        )
        eff_code = canon_code or raw_code.upper()
        store_list.append(
            {
                "code": eff_code or raw_code,
                "store_href": _local_store_href(eff_code),
                "name": mask_sensitive_text(raw_name or canon_name),
                "region": mask_sensitive_text(store.get("region") or ""),
                "supervisor": mask_sensitive_text(supervisor.get("name") or ""),
                "manager": mask_sensitive_text(manager.get("name") or ""),
                "manager_ok": bool(manager.get("open_id") or manager.get("phone")),
            }
        )
    store_list.sort(key=lambda item: (item["region"], item["code"]))
    return render_template(
        "contacts.html",
        store_list=store_list,
        sync_ok=request.args.get("sync_ok") == "1",
        sync_message=mask_sensitive_text(request.args.get("sync_msg", "")),
    )


_STORE_CONTACTS_READONLY_MSG = "门店联系人仅支持只读查看，请前往「猛士联络人」中台维护"


@app.route("/api/contacts/store", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
@app.route("/api/contacts/store/<path:subpath>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def api_contacts_store_readonly(subpath: str = ""):
    del subpath
    return jsonify(
        {
            "ok": False,
            "error": _STORE_CONTACTS_READONLY_MSG,
            "message": _STORE_CONTACTS_READONLY_MSG,
        }
    ), 403


@app.route("/stores/<store_code>")
def store_detail_page(store_code: str):
    denied = _require_roles(
        ("admin", "readonly_admin", "supervisor", "store"),
        as_json=False,
        message="当前账号无权查看单店 VIP 明细",
    )
    if denied is not None:
        return denied
    from bitable_sync import load_vip_cache
    from directory_sync import load_directory

    raw_code = str(store_code or "").strip().upper()
    host_hdr = _entity_host_header()
    directory = load_directory()
    local_by_code, local_by_name = _build_local_directory_indexes(directory)

    detail = _lookup_store_detail(raw_code, host_header=host_hdr)
    detail_code = str(detail.get("code") or "").strip().upper()
    canon_code = detail_code or raw_code
    local_store = local_by_code.get(canon_code) or local_by_code.get(raw_code)
    if local_store is None and detail.get("name"):
        local_store = local_by_name.get(str(detail.get("name") or "").strip())

    if _effective_role() == "store":
        store_name_probe = str(detail.get("name") or (local_store or {}).get("name") or "").strip()
        if not (
            _can_read_store(canon_code, store_name_probe, local_by_code=local_by_code, local_by_name=local_by_name)
            or _can_read_store(raw_code, store_name_probe, local_by_code=local_by_code, local_by_name=local_by_name)
        ):
            abort(403, description="门店角色仅可查看所属门店数据")

    match_codes = {
        c
        for c in (
            raw_code,
            canon_code,
            str((local_store or {}).get("code") or "").strip().upper(),
            str(detail.get("legacy_code") or "").strip().upper(),
        )
        if c
    }

    reminders = _load_vip_reminder_rows(
        host_header=host_hdr,
        limit=500,
        store_codes=match_codes,
        directory=directory,
    )

    try:
        vip_cache = load_vip_cache() or {}
    except Exception:  # noqa: BLE001
        vip_cache = {}

    vip_map = _lookup_store_vip_vehicles(match_codes, vip_cache)
    reminder_status_by_vin: dict[str, str] = {}
    for it in reminders.get("items") or []:
        vin_u = str(it.get("vin") or "").strip().upper()
        if not vin_u:
            continue
        if vin_u not in reminder_status_by_vin or it.get("status") == "pending":
            reminder_status_by_vin[vin_u] = str(it.get("status") or "sent")
        if vin_u not in vip_map:
            vip_map[vin_u] = vip_cache.get(vin_u) or {
                "vin": vin_u,
                "name": it.get("owner_name") or "",
                "vip_level": it.get("vip_level") or "",
                "customer_category": "",
                "vip_attrs": "",
                "series": it.get("series") or "",
            }

    vip_vins = sorted(vip_map.keys())
    vip_lookup = _lookup_vehicles_owners(vins=vip_vins, host_header=host_hdr) if vip_vins else {"by_vin": {}, "by_owner": {}}
    by_vin = vip_lookup.get("by_vin") or {}

    def _vip_level_rank(lv: str) -> int:
        s = str(lv or "").upper()
        if "黑金" in s or "S" in s:
            return 0
        if "A" in s:
            return 1
        if "B" in s:
            return 2
        return 3

    vip_customers: list[dict[str, Any]] = []
    for vin_u, info in vip_map.items():
        vinfo = by_vin.get(vin_u) if isinstance(by_vin.get(vin_u), dict) else {}
        vehicle_url = str(vinfo.get("vehicle_url") or "").strip() or _vehicle_profile_url(
            vin_u, host_header=host_hdr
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
                owner_id, host_header=host_hdr
            )
        rem_status = reminder_status_by_vin.get(vin_u, "")
        vip_customers.append(
            {
                "vin": vin_u,
                "vehicle_url": vehicle_url,
                "owner_id": owner_id,
                "owner_name": mask_sensitive_text(archive_name or str(info.get("name") or "").strip()),
                "owner_url": owner_url,
                "vip_level": mask_sensitive_text(str(info.get("vip_level") or "").strip()),
                "customer_category": mask_sensitive_text(str(info.get("customer_category") or "").strip()),
                "vip_attrs": mask_sensitive_text(str(info.get("vip_attrs") or "").strip()),
                "series": mask_sensitive_text(str(info.get("series") or vinfo.get("series") or "").strip()),
                "reminder_status": rem_status,
            }
        )
    vip_customers.sort(key=lambda r: (_vip_level_rank(r["vip_level"]), 0 if r["reminder_status"] == "pending" else 1, r["vin"]))

    store_name = mask_sensitive_text(
        str(detail.get("name") or (local_store or {}).get("name") or "").strip()
    )
    store_region = mask_sensitive_text(
        str(detail.get("region") or (local_store or {}).get("region") or "").strip()
    )
    if not store_name and reminders.get("items"):
        store_name = str(reminders["items"][0].get("store_name") or "").strip()
    if not store_region and reminders.get("items"):
        store_region = str(reminders["items"][0].get("region") or "").strip()

    raw_status = str(
        detail.get("store_status") or detail.get("status") or (local_store or {}).get("status") or ""
    ).strip().lower()
    is_known = bool(detail.get("found") or local_store or reminders.get("total") or vip_customers)
    if raw_status == "retired":
        store_status = "retired"
    elif is_known:
        store_status = "active"
    else:
        store_status = "unknown"

    store_info = {
        "code": canon_code or raw_code,
        "name": store_name,
        "region": store_region,
        "store_type": mask_sensitive_text(str(detail.get("store_type") or "").strip()),
        "store_func": mask_sensitive_text(str(detail.get("store_func") or "").strip()),
        "province": mask_sensitive_text(str(detail.get("province") or (local_store or {}).get("province") or "").strip()),
        "city": mask_sensitive_text(str(detail.get("city") or (local_store or {}).get("city") or "").strip()),
        "supervisor_name": mask_sensitive_text(
            str(((local_store or {}).get("supervisor") or {}).get("name") or detail.get("supervisor_name") or "").strip()
        ),
        "service_manager_names": _extract_manager_names(local_store, detail),
        "status": store_status,
        "is_known": is_known,
    }
    cross_links = _build_store_cross_links(
        store_info["code"],
        current_system="vip",
        host_header=host_hdr,
    )
    stats = {
        "vip_count": len(vip_customers),
        "pending_count": reminders.get("pending_count", 0),
        "sent_count": reminders.get("sent_count", 0),
        "total_reminders": reminders.get("total", 0),
    }

    return render_template(
        "store_detail.html",
        store=store_info,
        cross_links=cross_links,
        stats=stats,
        reminders=reminders,
        vip_customers=vip_customers,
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
        denied = _require_roles(("admin", "readonly_admin"), as_json=True, message="仅管理员可查看通知配置")
        if denied is not None:
            return denied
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


@app.route("/api/contacts/national", methods=["GET", "POST"])
def api_contacts_national():
    from directory_sync import build_staff_directory, national_rows_for_page, upsert_national_recipient

    if request.method == "GET":
        denied = _require_roles(("admin", "readonly_admin"), as_json=True, message="仅管理员可查看全国收件人接口")
        if denied is not None:
            return denied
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

    upsert_national_recipient(
        name=str(request.form.get("name") or ""),
        levels=request.form.getlist("levels"),
        orig_name=str(request.form.get("orig_name") or ""),
        orig_open_id=str(request.form.get("orig_open_id") or ""),
        open_id=str(request.form.get("open_id") or ""),
        phone=str(request.form.get("phone") or ""),
    )
    return redirect("/notifications", code=303)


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
    return redirect("/notifications", code=303)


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
        "store_code": value.get("store_code") or "",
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
    role = _effective_role()
    sync_state: dict[str, Any] = {}
    sync_path = RUNTIME_DIR / "bitable-sync-state.json"
    if sync_path.exists():
        try:
            sync_state = json.loads(sync_path.read_text(encoding="utf-8"))
        except Exception:
            sync_state = {}
    hub = dict(get_hub_status())
    if role == "store":
        allowed = set(_session_store_codes())
        if not allowed:
            vip_count = 0
            sent_count = 0
            hub["record_count"] = 0
        else:
            from bitable_sync import load_vip_cache

            try:
                vip_cache = load_vip_cache() or {}
            except Exception:  # noqa: BLE001
                vip_cache = {}
            rem = _load_vip_reminder_rows(host_header=_entity_host_header(), limit=500, store_codes=allowed)
            store_vips = _lookup_store_vip_vehicles(allowed, vip_cache)
            for it in rem.get("items") or []:
                v = str(it.get("vin") or "").strip().upper()
                if v and v not in store_vips:
                    store_vips[v] = {"vin": v}
            vip_count = len(store_vips)
            sent_count = int(rem.get("sent_count") or 0)
            hub["record_count"] = int(rem.get("total") or 0)
        return {
            "task_running": _task_state["running"],
            "scheduler_running": _task_state["scheduler_running"],
            "last_error": "",
            "last_result": None,
            "sync_state": {"synced_at": str(sync_state.get("synced_at") or "")},
            "vip_count": vip_count,
            "sent_count": sent_count,
            "dms_hub": hub,
            "latest_download": hub.get("synced_at") or "",
        }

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
    show_detail_state = role in ("admin", "readonly_admin", "supervisor")
    return {
        "task_running": _task_state["running"],
        "scheduler_running": _task_state["scheduler_running"],
        "last_error": _sanitize_ui_error(_task_state["last_error"]) if show_detail_state else "",
        "last_result": (
            mask_sensitive_obj(
                _task_state["last_result"],
                skip_keys=("url", "href", "vehicle_url", "owner_url", "action_url"),
            )
            if show_detail_state
            else None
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


def _safe_inline_json(data: object) -> str:
    return (
        json.dumps(data, ensure_ascii=False)
        .replace("/", "\\/")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def _render_vip_contacts_linkage_card() -> str:
    """在统一「通知管理」页面展示收件目录概览与「全国收件人」管理卡片。"""
    from directory_sync import build_staff_directory, load_directory, national_rows_for_page

    can_edit = _can_edit_todo_settings()
    directory: dict[str, Any] = {}
    store_count = 0
    try:
        directory = load_directory() or {}
        store_count = len(directory.get("stores") or [])
    except Exception:
        store_count = 0

    nat_rows: list[dict[str, Any]] = []
    try:
        nat_rows = national_rows_for_page()
    except Exception:
        nat_rows = []

    staff_options = build_staff_directory(directory) if can_edit else []

    rows_parts: list[str] = []
    for row in nat_rows:
        rname = escape(str(row.get("name") or "全国收件人").strip(), quote=True)
        oid_esc = escape(str(row.get("open_id") or "").strip(), quote=True)
        lv_list = [str(x).strip() for x in (row.get("levels") or []) if str(x).strip()]
        lv_disp = escape("、".join(lv_list) if lv_list else "全部")
        lv_csv = escape(",".join(lv_list), quote=True)
        status_tag = (
            '<span class="hc-tag hc-tag-on">已匹配</span>'
            if row.get("resolved")
            else '<span class="hc-tag hc-tag-off">待匹配</span>'
        )
        ops_td = (
            f'<td><div class="vip-nat-actions">'
            f'<button type="button" class="ant-btn ant-btn-sm" data-vnat-edit="{rname}" data-vnat-oid="{oid_esc}" data-vnat-levels="{lv_csv}">编辑</button>'
            f'<button type="button" class="ant-btn ant-btn-sm ant-btn-danger" data-vnat-del="{rname}" data-vnat-oid="{oid_esc}">删除</button>'
            f"</div></td>"
            if can_edit
            else ""
        )
        rows_parts.append(f"<tr><td>{rname}</td><td>{lv_disp}</td><td>{status_tag}</td>{ops_td}</tr>")

    if rows_parts:
        nat_tbody_html = "".join(rows_parts)
    else:
        colspan = 4 if can_edit else 3
        nat_tbody_html = f'<tr><td colspan="{colspan}" class="muted">暂无全国收件人</td></tr>'

    nat_head_right = (
        '<button type="button" class="ant-btn ant-btn-primary ant-btn-sm" id="btn-vip-nat-add">'
        '<svg class="ai" aria-hidden="true"><use href="#i-plus"/></svg>新增全国收件人</button>'
        if can_edit
        else '<span class="ant-tag">只读</span>'
    )
    nat_ops_th = "<th>操作</th>" if can_edit else ""

    if can_edit:
        staff_json = _safe_inline_json(staff_options)
        nat_modal_and_js = f"""
<div class="hc-modal-mask" id="vip-nat-modal" role="dialog" aria-modal="true" aria-labelledby="vip-nat-modal-title">
  <div class="hc-modal-dialog is-sm">
    <div class="hc-modal-head">
      <h3 id="vip-nat-modal-title">新增全国收件人</h3>
      <button type="button" class="ds-close" id="vip-nat-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <form id="vip-nat-form" data-feedback-off>
      <div class="hc-modal-body">
        <input type="hidden" id="vip-nat-orig-name" value="">
        <input type="hidden" id="vip-nat-orig-oid" value="">
        <input type="hidden" id="vip-nat-oid" value="">
        <div class="hc-field">
          <label for="vip-staff-search">从员工目录选择</label>
          <input class="ant-input" type="text" id="vip-staff-search" placeholder="输入姓名、区域或门店筛选">
          <div class="vip-staff-list" id="vip-staff-list"></div>
        </div>
        <div class="hc-field">
          <label for="vip-nat-name">姓名</label>
          <input class="ant-input" type="text" id="vip-nat-name" placeholder="请输入姓名" required>
        </div>
        <div class="hc-field">
          <span class="vip-field-lbl">客户级别（不选表示全部级别）</span>
          <div class="ant-flex" style="align-items:center;gap:14px;flex-wrap:wrap;min-height:36px;">
            <label class="ant-checkbox"><input type="checkbox" name="vip_nat_level" value="S级"> S级</label>
            <label class="ant-checkbox"><input type="checkbox" name="vip_nat_level" value="A级"> A级</label>
            <label class="ant-checkbox"><input type="checkbox" name="vip_nat_level" value="B级"> B级</label>
          </div>
        </div>
        <details class="vip-ext-box" id="vip-ext-details">
          <summary>+ 维护外部人员手机号（选填）</summary>
          <div class="hc-field" style="margin-top:10px;">
            <label for="vip-nat-phone">手机号</label>
            <input class="ant-input" type="text" id="vip-nat-phone" placeholder="11 位手机号（仅用于匹配飞书账号）">
          </div>
        </details>
        <div class="vip-nat-err" id="vip-nat-err" role="alert"></div>
      </div>
      <div class="hc-modal-foot">
        <button type="button" class="ant-btn" id="vip-nat-cancel">取消</button>
        <button type="submit" class="ant-btn ant-btn-primary">保存</button>
      </div>
    </form>
  </div>
</div>
<script type="application/json" id="vip-staff-boot">{staff_json}</script>
<script>
(function(){{
  var staffBoot = document.getElementById('vip-staff-boot');
  var staffList = [];
  try {{ staffList = JSON.parse(staffBoot ? staffBoot.textContent : '[]') || []; }} catch (_e) {{ staffList = []; }}

  var modal = document.getElementById('vip-nat-modal');
  var form = document.getElementById('vip-nat-form');
  var tbody = document.getElementById('vip-nat-tbody');
  var countEl = document.getElementById('vip-nat-count');
  var titleEl = document.getElementById('vip-nat-modal-title');
  var origNameEl = document.getElementById('vip-nat-orig-name');
  var origOidEl = document.getElementById('vip-nat-orig-oid');
  var oidEl = document.getElementById('vip-nat-oid');
  var nameEl = document.getElementById('vip-nat-name');
  var phoneEl = document.getElementById('vip-nat-phone');
  var searchEl = document.getElementById('vip-staff-search');
  var listBox = document.getElementById('vip-staff-list');
  var extDetails = document.getElementById('vip-ext-details');
  var errEl = document.getElementById('vip-nat-err');
  if (!modal || !form || !tbody) return;

  function esc(s) {{
    return String(s == null ? '' : s).replace(/[&<>"']/g, function(ch){{
      return ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}})[ch];
    }});
  }}
  function syncScrollLock() {{
    if (window.MheroModalLock && typeof window.MheroModalLock.sync === 'function') {{
      window.MheroModalLock.sync();
      return;
    }}
    var anyOpen = !!document.querySelector('.hc-modal-mask.is-open');
    document.body.style.overflow = anyOpen ? 'hidden' : '';
    document.documentElement.style.overflow = anyOpen ? 'hidden' : '';
  }}
  function showErr(msg) {{
    if (!errEl) return;
    errEl.textContent = msg || '';
    errEl.style.display = msg ? '' : 'none';
  }}
  function renderStaff(query) {{
    if (!listBox) return;
    var q = String(query || '').trim().toLowerCase();
    var filtered = staffList.filter(function(it){{
      if (!q) return true;
      return (it.name + ' ' + it.role_label + ' ' + it.region + ' ' + it.store_name).toLowerCase().indexOf(q) !== -1;
    }}).slice(0, 60);
    if (!filtered.length) {{
      listBox.innerHTML = '<div style="padding:10px 12px;font-size:13px;color:var(--color-text-secondary,#737373);">未找到匹配人员</div>';
      return;
    }}
    var curOid = oidEl ? oidEl.value : '';
    listBox.innerHTML = filtered.map(function(it){{
      var sub = [it.role_label, it.region, it.store_name].filter(Boolean).join(' · ');
      var sel = curOid && curOid === it.open_id ? ' is-selected' : '';
      return '<button type="button" class="vip-staff-item' + sel + '" data-pick-oid="' + esc(it.open_id) + '" data-pick-name="' + esc(it.name) + '">' +
        '<span>' + esc(it.name) + '</span>' +
        '<span class="vip-staff-sub">' + esc(sub) + '</span>' +
        '</button>';
    }}).join('');
  }}
  function renderRows(items) {{
    if (countEl) countEl.textContent = String((items || []).length);
    if (!items || !items.length) {{
      tbody.innerHTML = '<tr><td colspan="4" class="muted">暂无全国收件人</td></tr>';
      return;
    }}
    tbody.innerHTML = items.map(function(it){{
      var lvs = (it.levels && it.levels.length) ? it.levels.join('、') : '全部';
      var lvData = (it.levels || []).join(',');
      var tag = it.resolved ? '<span class="hc-tag hc-tag-on">已匹配</span>' : '<span class="hc-tag hc-tag-off">待匹配</span>';
      return '<tr>' +
        '<td>' + esc(it.name) + '</td>' +
        '<td>' + esc(lvs) + '</td>' +
        '<td>' + tag + '</td>' +
        '<td><div class="vip-nat-actions">' +
          '<button type="button" class="ant-btn ant-btn-sm" data-vnat-edit="' + esc(it.name) + '" data-vnat-oid="' + esc(it.open_id || '') + '" data-vnat-levels="' + esc(lvData) + '">编辑</button>' +
          '<button type="button" class="ant-btn ant-btn-sm ant-btn-danger" data-vnat-del="' + esc(it.name) + '" data-vnat-oid="' + esc(it.open_id || '') + '">删除</button>' +
        '</div></td></tr>';
    }}).join('');
  }}
  function openModal(mode, name, oid, levelsCsv) {{
    titleEl.textContent = mode === 'edit' ? ('编辑全国收件人：' + name) : '新增全国收件人';
    origNameEl.value = mode === 'edit' ? (name || '') : '';
    origOidEl.value = mode === 'edit' ? (oid || '') : '';
    oidEl.value = oid || '';
    nameEl.value = name || '';
    phoneEl.value = '';
    searchEl.value = '';
    if (extDetails) extDetails.open = false;
    var lvSet = new Set(String(levelsCsv || '').split(',').map(function(x){{ return x.trim(); }}).filter(Boolean));
    document.querySelectorAll('input[name="vip_nat_level"]').forEach(function(cb){{ cb.checked = lvSet.has(cb.value); }});
    showErr('');
    renderStaff('');
    modal.classList.add('is-open');
    syncScrollLock();
  }}
  function closeModal() {{
    modal.classList.remove('is-open');
    syncScrollLock();
  }}
  async function confirmDelete(name, oid) {{
    var ok = false;
    if (window.MheroFeedback && typeof window.MheroFeedback.confirm === 'function') {{
      ok = await window.MheroFeedback.confirm({{
        title: '确认删除全国收件人',
        content: '确认删除全国收件人「' + name + '」吗？',
        type: 'error',
        danger: true,
        okText: '确认删除',
        cancelText: '取消'
      }});
    }}
    if (!ok) return;
    try {{
      var resp = await fetch('/api/contacts/national/delete', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ name: name, open_id: oid }})
      }});
      var data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || '删除失败');
      renderRows(data.items || []);
      if (window.MheroFeedback) window.MheroFeedback.toast('已删除全国收件人', 'success');
    }} catch (err) {{
      if (window.MheroFeedback) window.MheroFeedback.toast(err.message || '删除失败', 'error');
    }}
  }}

  var addBtn = document.getElementById('btn-vip-nat-add');
  if (addBtn) addBtn.addEventListener('click', function(){{ openModal('add', '', '', ''); }});
  var closeBtn = document.getElementById('vip-nat-close');
  var cancelBtn = document.getElementById('vip-nat-cancel');
  if (closeBtn) closeBtn.addEventListener('click', closeModal);
  if (cancelBtn) cancelBtn.addEventListener('click', closeModal);
  modal.addEventListener('click', function(e){{ if (e.target === modal) closeModal(); }});
  document.addEventListener('keydown', function(e){{
    if (e.key === 'Escape' && modal.classList.contains('is-open')) closeModal();
  }});

  if (searchEl) searchEl.addEventListener('input', function(){{ renderStaff(searchEl.value); }});
  if (listBox) listBox.addEventListener('click', function(e){{
    var btn = e.target.closest('[data-pick-oid]');
    if (!btn) return;
    oidEl.value = btn.getAttribute('data-pick-oid') || '';
    nameEl.value = btn.getAttribute('data-pick-name') || '';
    renderStaff(searchEl ? searchEl.value : '');
    showErr('');
  }});

  tbody.addEventListener('click', function(e){{
    var editBtn = e.target.closest('[data-vnat-edit]');
    if (editBtn) {{
      openModal('edit', editBtn.getAttribute('data-vnat-edit'), editBtn.getAttribute('data-vnat-oid'), editBtn.getAttribute('data-vnat-levels'));
      return;
    }}
    var delBtn = e.target.closest('[data-vnat-del]');
    if (delBtn) confirmDelete(delBtn.getAttribute('data-vnat-del') || '', delBtn.getAttribute('data-vnat-oid') || '');
  }});

  form.addEventListener('submit', async function(e){{
    e.preventDefault();
    showErr('');
    var levels = [];
    document.querySelectorAll('input[name="vip_nat_level"]:checked').forEach(function(cb){{ levels.push(cb.value); }});
    var payload = {{
      orig_name: origNameEl.value.trim(),
      orig_open_id: origOidEl.value.trim(),
      name: nameEl.value.trim(),
      open_id: oidEl.value.trim(),
      phone: phoneEl.value.trim(),
      levels: levels
    }};
    if (!payload.name) {{ showErr('请输入姓名'); return; }}
    try {{
      var resp = await fetch('/api/contacts/national', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(payload)
      }});
      var data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || '保存失败');
      renderRows(data.items || []);
      closeModal();
      if (window.MheroFeedback) window.MheroFeedback.toast('已保存全国收件人', 'success');
    }} catch (err) {{
      showErr(err.message || '保存失败');
    }}
  }});
}})();
</script>
"""
    else:
        nat_modal_and_js = ""

    return f"""
<style>
.vip-top-stack {{ display: flex; flex-direction: column; gap: 16px; }}
.vip-link-card {{
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2xl, 16px);
  padding: 16px 20px;
  display: flex; flex-direction: column; gap: 12px;
}}
.vip-link-head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }}
.vip-link-title {{ margin: 0; font-size: 15.5px; font-weight: 600; color: var(--color-text-primary, #0a0a0a); }}
.vip-link-meta {{ font-size: 12.5px; color: var(--color-text-secondary, #737373); font-weight: 400; }}
.vip-link-nat {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 13px; color: var(--color-text-primary, #171717); }}
.vip-nat-actions {{ display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
.vip-staff-list {{
  max-height: 210px; overflow-y: auto; overscroll-behavior: contain;
  border: 1px solid var(--ant-color-split, #e5e5e5); border-radius: 12px;
  background: var(--ant-color-bg-container, #fff);
}}
.vip-staff-item {{
  width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 9px 12px; border: 0; border-bottom: 1px solid var(--ant-color-split, #f0f0f0);
  background: transparent; text-align: left; cursor: pointer; font-family: inherit; font-size: 13.5px;
  color: var(--color-text-primary, #171717);
}}
.vip-staff-item:last-child {{ border-bottom: 0; }}
.vip-staff-item:hover, .vip-staff-item.is-selected {{ background: var(--color-pill-tab-blue-selected-background, #eff6ff); }}
.vip-staff-sub {{ font-size: 12px; color: var(--color-text-secondary, #737373); }}
.vip-nat-err {{ font-size: 13px; color: #dc2626; display: none; }}
.vip-ext-box {{ border: 1px solid var(--ant-color-split, #e5e5e5); border-radius: 12px; padding: 12px 14px; background: var(--color-background-secondary-default, #fafafa); }}
.vip-ext-box summary {{ cursor: pointer; font-size: 13.5px; font-weight: 600; color: var(--color-text-primary, #171717); list-style: none; }}
.vip-ext-box summary::-webkit-details-marker {{ display: none; }}
.vip-field-lbl {{ font-size: 13px; font-weight: 600; color: var(--color-text-primary, #171717); }}
</style>
<div class="vip-top-stack">
<section class="vip-link-card" id="vip-contacts-linkage-card">
  <div class="vip-link-head">
    <h2 class="vip-link-title">收件目录</h2>
    <a class="ant-btn ant-btn-sm" href="/contacts">查看门店联系人</a>
  </div>
  <div class="vip-link-nat">
    <span class="hc-tag hc-tag-role">门店 {store_count} 家</span>
    <span class="hc-tag hc-tag-role">每日 00:00 / 09:00</span>
  </div>
</section>
<section class="vip-link-card" id="vip-national-card">
  <div class="vip-link-head">
    <h2 class="vip-link-title">全国收件人 <span class="vip-link-meta"><span id="vip-nat-count">{len(nat_rows)}</span> 人</span></h2>
    {nat_head_right}
  </div>
  <div class="tw ant-table-wrap">
    <table>
      <thead><tr><th data-card-title>姓名</th><th>客户级别</th><th>飞书账号</th>{nat_ops_th}</tr></thead>
      <tbody id="vip-nat-tbody">{nat_tbody_html}</tbody>
    </table>
  </div>
</section>
</div>
{nat_modal_and_js}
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
