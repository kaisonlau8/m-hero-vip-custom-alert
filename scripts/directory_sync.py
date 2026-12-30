"""同步「猛士联络人」特约店目录（兼容旧多维表格），并读写本系统全国收件人。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PLUGIN_ROOT / ".env")

from feishu_client import BASE_URL, _auth_headers, cached_open_id, resolve_phone_to_open_id  # noqa: E402
from time_utils import beijing_strftime  # noqa: E402

DIRECTORY_PATH = PLUGIN_ROOT / "data" / "store_directory.json"
NATIONAL_PATH = PLUGIN_ROOT / "config" / "national_recipients.json"
SYNC_STATE_PATH = PLUGIN_ROOT / ".runtime" / "directory-sync-state.json"


def _contacts_config() -> tuple[str, str, str]:
    url = os.getenv("MHERO_CONTACTS_URL", "").strip().rstrip("/")
    token = os.getenv("MHERO_CONTACTS_TOKEN", "").strip()
    export_file = os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    return url, token, export_file


def _directory_config() -> tuple[str, str, str]:
    app_token = os.getenv("DIRECTORY_BITABLE_APP_TOKEN", "").strip()
    table_id = os.getenv("DIRECTORY_TABLE_ID", "").strip()
    view_id = os.getenv("DIRECTORY_VIEW_ID", "").strip()
    if not app_token or not table_id:
        raise RuntimeError("缺少 MHERO_CONTACTS_URL / MHERO_CONTACTS_EXPORT_PATH（或旧 DIRECTORY_BITABLE_* 配置）")
    return app_token, table_id, view_id


def _field_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            text = _field_text(item)
            if text:
                parts.append(text)
        return "".join(parts).strip()
    if isinstance(value, dict):
        for key in ("text", "name", "en_name"):
            if value.get(key):
                return str(value.get(key)).strip()
    return str(value).strip()


_HUAZHONG_ALIASES = frozenset({
    "华中1区", "华中2区", "华中一区", "华中二区",
    "华中1", "华中2", "华中一", "华中二",
})


def normalize_region(value: Any) -> Any:
    """目录区域：去空白后精确匹配合并别名，写成「华中区」；其它值原样保留。"""
    if not isinstance(value, str):
        return value
    key = "".join(value.split())
    if key in _HUAZHONG_ALIASES:
        return "华中区"
    return value


def _normalize_phone(value: Any) -> str:
    phone = _field_text(value).replace("+86-", "").replace("+86", "").replace(" ", "").replace("-", "")
    if phone.endswith(".0") and phone[:-2].isdigit():
        phone = phone[:-2]
    return phone


def _parse_user(value: Any) -> tuple[str, str]:
    items = value if isinstance(value, list) else ([value] if isinstance(value, dict) else [])
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("en_name") or "").strip()
        open_id = str(item.get("id") or item.get("open_id") or "").strip()
        if name or open_id:
            return name, open_id
    return "", ""


def _normalize_field_name(name: Any) -> str:
    """去掉字段名中的空白（含全角空格），兼容「负责人 1」和「负责人1」。"""
    return "".join(str(name).split())


def _parse_service_managers(fields: dict) -> list[dict]:
    """解析 1..4 号售后业务负责人，旧的未编号字段视为 1 号。

    字段名忽略空白，同名别名取第一个非空值。1 号槽位：编号字段（人或手机号任一非空）整体优先，
    全空时才整体使用旧字段，不把两个人的信息拼在一起。按 open_id（否则姓名）去重，
    重复时把缺的手机号/open_id 补到先出现的那条上。
    """
    normalized: dict[str, Any] = {}
    for key, value in fields.items():
        nk = _normalize_field_name(key)
        if nk not in normalized or (not normalized[nk] and value):
            normalized[nk] = value
    name_prefix = "门店售后业务负责人"
    phone_prefix = "售后业务负责人手机号"
    managers: list[dict] = []
    index: dict[str, dict] = {}
    for slot in range(1, 5):
        name, open_id = _parse_user(normalized.get(f"{name_prefix}{slot}"))
        phone = _normalize_phone(normalized.get(f"{phone_prefix}{slot}"))
        if slot == 1 and not name and not open_id and not phone:
            name, open_id = _parse_user(normalized.get(name_prefix))
            phone = _normalize_phone(normalized.get(phone_prefix))
        if not name and not open_id and not phone:
            continue
        identity = open_id or name
        if identity and identity in index:
            kept = index[identity]
            kept["phone"] = kept["phone"] or phone
            kept["open_id"] = kept["open_id"] or open_id
            continue
        person = {"name": name, "phone": phone, "open_id": open_id}
        if identity:
            index[identity] = person
        managers.append(person)
    return managers


def _fetch_records() -> list[dict]:
    app_token, table_id, view_id = _directory_config()
    records: list[dict] = []
    page_token = ""
    while True:
        params: dict[str, Any] = {"page_size": 500, "user_id_type": "open_id"}
        if view_id:
            params["view_id"] = view_id
        if page_token:
            params["page_token"] = page_token
        resp = requests.get(
            f"{BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            headers=_auth_headers(),
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(f"拉取门店联系人失败: {payload.get('msg') or payload}")
        data = payload.get("data") or {}
        for item in data.get("items") or []:
            records.append(item.get("fields") or {})
        if not data.get("has_more"):
            break
        page_token = data.get("page_token") or ""
        if not page_token:
            break
    return records


def records_to_stores(records: list[dict]) -> tuple[list[dict], list[str]]:
    stores: list[dict] = []
    missing: list[str] = []
    for fields in records:
        code = _field_text(fields.get("店代码") or fields.get("门店编码"))
        if not code:
            continue
        sup_name, sup_open_id = _parse_user(fields.get("督导"))
        managers = _parse_service_managers(fields)
        mgr = managers[0] if managers else {"name": "", "phone": "", "open_id": ""}
        name = _field_text(fields.get("店名称") or fields.get("门店名称"))
        if not managers:
            missing.append(f"{code} {name}".strip())
        stores.append(
            {
                "code": code,
                "name": name,
                "region": normalize_region(_field_text(fields.get("区域"))),
                "province": _field_text(fields.get("门店省")),
                "city": _field_text(fields.get("门店市")),
                "district": _field_text(fields.get("门店区")),
                "supervisor": {
                    "name": sup_name,
                    "phone": _normalize_phone(fields.get("督导手机号")),
                    "open_id": sup_open_id,
                },
                "service_manager": mgr,
                "service_managers": managers,
            }
        )
    return stores, missing


_LIVE_DIR_CACHE: dict[str, Any] = {"sig": None, "data": None}


def _file_sig(raw_path: str) -> tuple[str, int, int] | None:
    p = str(raw_path or "").strip()
    if not p:
        return None
    try:
        fp = Path(p).expanduser()
        st = fp.stat()
        if not fp.is_file():
            return None
        return (str(fp), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _get_store_groups_client():
    try:
        from mhero_auth import store_groups as _sg

        return _sg
    except ImportError:
        return None


def resolve_store_via_groups(store_code: str = "", store_name: str = "") -> dict | None:
    """实时查询 mhero_auth.store_groups（门店关联）解析标准门店编码、标准门店名称与售后区域。"""
    sg = _get_store_groups_client()
    if sg is None or not sg.is_available():
        return None
    code = _field_text(store_code)
    name = _field_text(store_name)
    res = None
    if code:
        res = sg.resolve_store(code)
    if (res is None or res.get("status") != "mapped") and name:
        name_res = sg.resolve_store(name)
        if name_res is not None and (name_res.get("status") == "mapped" or res is None):
            res = name_res
    return res


def apply_store_groups_to_task(task: dict) -> dict:
    """按最新「门店关联」快照实时规范化保养任务/VIP 匹配项的门店编码、门店名称与售后区域。"""
    out = dict(task)
    resolved = resolve_store_via_groups(out.get("store_code", ""), out.get("store_name", ""))
    if resolved is None:
        return out
    status = str(resolved.get("status") or "").strip()
    if status == "mapped":
        canon_code = _field_text(resolved.get("code"))
        canon_name = _field_text(resolved.get("name"))
        canon_region = normalize_region(_field_text(resolved.get("region")))
        if canon_code:
            if _field_text(out.get("store_code")) != canon_code:
                out.setdefault("_raw_store_code", _field_text(out.get("store_code")))
            out["store_code"] = canon_code
        if canon_name:
            if _field_text(out.get("store_name")) != canon_name:
                out.setdefault("_raw_store_name", _field_text(out.get("store_name")))
            out["store_name"] = canon_name
        if canon_region:
            if _field_text(out.get("region")) != canon_region:
                out.setdefault("_raw_region", _field_text(out.get("region")))
            out["region"] = canon_region
        out["_store_group_status"] = "mapped"
    elif status in ("non_store", "pending"):
        out["_store_group_status"] = status
    return out


def _load_live_contacts_directory() -> dict | None:
    """当 MHERO_CONTACTS_EXPORT_PATH 存在时，按 mtime 实时热读猛士联络人共享目录与门店关联。"""
    _, _, export_file = _contacts_config()
    c_sig = _file_sig(export_file)
    if c_sig is None:
        return None
    sg = _get_store_groups_client()
    g_sig = (
        sg.snapshot_signature()
        if (sg is not None and sg.is_available())
        else _file_sig(os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip())
    )
    sig = (c_sig, g_sig)
    if _LIVE_DIR_CACHE.get("sig") == sig and isinstance(_LIVE_DIR_CACHE.get("data"), dict):
        return dict(_LIVE_DIR_CACHE["data"])
    try:
        payload = json.loads(Path(c_sig[0]).read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("stores"), list):
            return None
        groups_snap = _load_groups_snapshot()
        stores, _ = _convert_contacts_payload(payload, groups_snap, resolve_missing=False)
        if not stores:
            return None
        regions = sorted({normalize_region(s["region"]) for s in stores if s.get("region")})
        out: dict[str, Any] = {
            "synced_at": str(payload.get("synced_at") or ""),
            "source": "m-hero-contacts",
            "stores": stores,
            "regions": regions,
        }
        if groups_snap:
            out["segments"] = groups_snap.get("segments") or []
            out["store_mappings"] = groups_snap.get("store_mappings") or {}
        _LIVE_DIR_CACHE["sig"] = sig
        _LIVE_DIR_CACHE["data"] = out
        return dict(out)
    except Exception:  # noqa: BLE001
        return None


def load_directory() -> dict:
    live = _load_live_contacts_directory()
    if live is not None:
        return live
    if not DIRECTORY_PATH.exists():
        return {"stores": [], "regions": []}
    with open(DIRECTORY_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return {"stores": [], "regions": []}
    data = dict(data)
    stores = data.get("stores")
    if isinstance(stores, list):
        mapped_stores = []
        for store in stores:
            if isinstance(store, dict) and "region" in store:
                store = {**store, "region": normalize_region(store.get("region"))}
            mapped_stores.append(store)
        data["stores"] = mapped_stores
    regions = data.get("regions")
    if isinstance(regions, list):
        deduped = []
        for region in regions:
            mapped = normalize_region(region)
            if mapped not in deduped:
                deduped.append(mapped)
        data["regions"] = deduped
    sg = _get_store_groups_client()
    if sg is not None and sg.is_available():
        try:
            snap = sg.load_snapshot()
            if isinstance(snap, dict):
                if isinstance(snap.get("store_mappings"), dict):
                    data["store_mappings"] = snap["store_mappings"]
                if isinstance(snap.get("segments"), list):
                    data["segments"] = snap["segments"]
                groups_by_code = {
                    str(s.get("code") or "").strip(): s
                    for s in (snap.get("stores") or [])
                    if isinstance(s, dict) and str(s.get("code") or "").strip()
                }
                if groups_by_code and isinstance(data.get("stores"), list):
                    merged_stores = []
                    for s in data["stores"]:
                        if isinstance(s, dict) and str(s.get("code") or "").strip() in groups_by_code:
                            gm = groups_by_code[str(s["code"]).strip()]
                            s = {
                                **s,
                                "aliases": list(gm.get("aliases") or s.get("aliases") or []),
                                "segments": list(gm.get("segments") or s.get("segments") or []),
                            }
                        merged_stores.append(s)
                    data["stores"] = merged_stores
        except Exception:  # noqa: BLE001
            pass
    return data


def load_sync_state() -> dict:
    state: dict[str, Any] = {}
    if SYNC_STATE_PATH.exists():
        try:
            with open(SYNC_STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                state = dict(data)
        except Exception:
            state = {}
    live = _load_live_contacts_directory()
    if live is not None:
        live_ts = str(live.get("synced_at") or "")
        if not state or (live_ts and live_ts >= str(state.get("synced_at") or "")):
            state.update(
                {
                    "ok": True,
                    "source": "m-hero-contacts",
                    "synced_at": live_ts,
                    "store_count": len(live.get("stores") or []),
                    "region_count": len(live.get("regions") or []),
                }
            )
    return state


def _normalize_contact_person(raw: Any, *, resolve_missing: bool = True) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {"name": "", "phone": "", "open_id": ""}
    name = _field_text(raw.get("name"))
    phone = _normalize_phone(raw.get("phone"))
    open_id = _field_text(raw.get("open_id"))
    if resolve_missing and not open_id and phone:
        try:
            open_id = resolve_phone_to_open_id(phone) or ""
        except Exception as exc:  # noqa: BLE001
            print(f"[directory-sync] 按手机号解析 open_id 失败 ({name or phone}): {exc}")
    return {"name": name, "phone": phone, "open_id": open_id}


def _fetch_contacts_payload() -> dict[str, Any]:
    url, token, export_file = _contacts_config()
    http_err: Exception | None = None
    if url:
        headers = {"X-MHero-Token": token} if token else {}
        endpoint = url if url.endswith("/api/v1/directory") else f"{url}/api/v1/directory"
        try:
            resp = requests.get(endpoint, headers=headers, timeout=15)
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and isinstance(payload.get("stores"), list):
                return payload
            raise RuntimeError("猛士联络人接口返回格式异常")
        except Exception as exc:  # noqa: BLE001
            http_err = exc
    if export_file:
        path = Path(export_file)
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("stores"), list):
                return payload
            raise RuntimeError(f"猛士联络人导出文件格式异常: {path}")
        if http_err is None:
            raise RuntimeError(f"猛士联络人导出文件不存在: {path}")
    if http_err is not None:
        raise RuntimeError(f"从猛士联络人拉取联系人失败: {http_err}") from http_err
    raise RuntimeError("未配置 MHERO_CONTACTS_URL 或 MHERO_CONTACTS_EXPORT_PATH")


def _load_groups_snapshot() -> dict[str, Any]:
    """实时读取「门店与用户分群（m-hero-groups）」快照（优先 mhero_auth.store_groups 零延迟热读）。"""
    sg = _get_store_groups_client()
    if sg is not None and sg.is_available():
        try:
            snap = sg.load_snapshot()
            if isinstance(snap, dict) and isinstance(snap.get("stores"), list):
                return snap
        except Exception:  # noqa: BLE001
            pass
    export_file = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if export_file:
        path = Path(export_file).expanduser()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("stores"), list):
                    return data
            except Exception:  # noqa: BLE001
                pass
    url = os.getenv("MHERO_GROUPS_URL", "").strip().rstrip("/")
    if url:
        endpoint = url if url.endswith("/api/v1/export") else f"{url}/api/v1/export"
        token = os.getenv("MHERO_GROUPS_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            resp = requests.get(endpoint, headers=headers, timeout=8)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("stores"), list):
                return data
        except Exception:  # noqa: BLE001
            pass
    return {}


def _convert_contacts_payload(
    payload: dict[str, Any],
    groups_snap: dict[str, Any],
    *,
    resolve_missing: bool = True,
) -> tuple[list[dict], list[str]]:
    groups_by_code = {
        str(s.get("code") or "").strip(): s
        for s in (groups_snap.get("stores") or [])
        if isinstance(s, dict) and str(s.get("code") or "").strip()
    }
    stores: list[dict] = []
    missing: list[str] = []
    for raw in payload.get("stores") or []:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("status") or "active").strip().lower() == "retired":
            continue
        code = _field_text(raw.get("code"))
        if not code:
            continue
        name = _field_text(raw.get("name"))
        sup = _normalize_contact_person(raw.get("supervisor"), resolve_missing=resolve_missing)
        raw_mgrs = raw.get("service_managers")
        if not isinstance(raw_mgrs, list):
            single = raw.get("service_manager")
            raw_mgrs = [single] if isinstance(single, dict) else []
        managers = []
        for item in raw_mgrs:
            person = _normalize_contact_person(item, resolve_missing=resolve_missing)
            if person["name"] or person["phone"] or person["open_id"]:
                managers.append(person)
        mgr = dict(managers[0]) if managers else {"name": "", "phone": "", "open_id": ""}
        if not managers:
            missing.append(f"{code} {name}".strip())
        g_meta = groups_by_code.get(code) or {}
        stores.append(
            {
                "code": code,
                "name": name,
                "region": normalize_region(_field_text(raw.get("region"))),
                "province": _field_text(raw.get("province")),
                "city": _field_text(raw.get("city")),
                "district": _field_text(raw.get("district")),
                "aliases": list(g_meta.get("aliases") or []),
                "segments": list(g_meta.get("segments") or []),
                "supervisor": sup,
                "service_manager": mgr,
                "service_managers": managers,
            }
        )
    return stores, missing


def fetch_stores_from_contacts(*, resolve_missing: bool = True) -> tuple[list[dict], list[str]]:
    payload = _fetch_contacts_payload()
    groups_snap = _load_groups_snapshot()
    return _convert_contacts_payload(payload, groups_snap, resolve_missing=resolve_missing)


def sync_directory() -> dict:
    url, _, export_file = _contacts_config()
    if url or export_file:
        stores, missing = fetch_stores_from_contacts()
        record_count = len(stores)
        source = "m-hero-contacts"
    else:
        records = _fetch_records()
        stores, missing = records_to_stores(records)
        record_count = len(records)
        source = "bitable"
    if not stores:
        raise RuntimeError("猛士联络人未返回有效门店")
    regions = sorted({s["region"] for s in stores if s.get("region")})
    groups_snap = _load_groups_snapshot()
    synced_at = beijing_strftime("%Y-%m-%d %H:%M:%S")
    DIRECTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    dir_payload: dict[str, Any] = {
        "synced_at": synced_at,
        "source": source,
        "stores": stores,
        "regions": regions,
    }
    if groups_snap:
        dir_payload["segments"] = groups_snap.get("segments") or []
        dir_payload["store_mappings"] = groups_snap.get("store_mappings") or {}
    with open(DIRECTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(dir_payload, f, ensure_ascii=False, indent=2)
    for label in missing:
        print(f"[directory-sync] 无售后负责人: {label}")
    result = {
        "ok": True,
        "source": source,
        "synced_at": synced_at,
        "record_count": record_count,
        "store_count": len(stores),
        "region_count": len(regions),
        "missing_manager_count": len(missing),
    }
    SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(SYNC_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[directory-sync] 来源={source} 门店 {result['store_count']} 家，区域 {result['region_count']} 个")
    return result


NATIONAL_LEVELS = ("S级", "A级", "B级")


def _normalize_levels(value: Any) -> list[str]:
    """客户级别。空列表表示全部。S级 会匹配「S级」和「S级（高管）」。"""
    if value is None:
        return []
    raw_items = value if isinstance(value, list) else str(value).replace("，", ",").split(",")
    out: list[str] = []
    for item in raw_items:
        text = str(item or "").strip()
        if not text or text in {"全部", "*"}:
            continue
        if text in {"S", "S级", "S级（高管）"}:
            text = "S级"
        elif text in {"A", "A级", "A级（中层）"}:
            text = "A级"
        elif text in {"B", "B级"}:
            text = "B级"
        if text not in out:
            out.append(text)
    return out


def national_level_matches(levels: list[str] | None, vip_level: str) -> bool:
    selected = _normalize_levels(levels or [])
    if not selected:
        return True
    current = str(vip_level or "").strip()
    if not current:
        return False
    return any(current == level or current.startswith(level) for level in selected)


def load_national_recipients() -> list[dict]:
    if not NATIONAL_PATH.exists():
        return []
    with open(NATIONAL_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    raw = data.get("recipients") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        phone = str(item.get("phone") or "").strip()
        open_id = str(item.get("open_id") or "").strip()
        levels = _normalize_levels(item.get("levels"))
        if name or phone or open_id:
            out.append({"name": name, "phone": phone, "open_id": open_id, "levels": levels})
    return out


def save_national_recipients(items: list[dict]) -> list[dict]:
    cleaned = []
    for item in items:
        name = str(item.get("name") or "").strip()
        phone = str(item.get("phone") or "").replace("+86-", "").replace("+86", "").replace(" ", "").replace("-", "")
        open_id = str(item.get("open_id") or "").strip()
        levels = _normalize_levels(item.get("levels"))
        if not open_id and phone:
            open_id = resolve_phone_to_open_id(phone) or ""
        if not name and not phone and not open_id:
            continue
        cleaned.append({"name": name, "phone": phone, "open_id": open_id, "levels": levels})
    NATIONAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(NATIONAL_PATH, "w", encoding="utf-8") as f:
        json.dump({"recipients": cleaned}, f, ensure_ascii=False, indent=2)
    return cleaned


def national_rows_for_page() -> list[dict]:
    rows = []
    for item in load_national_recipients():
        open_id = item.get("open_id") or ""
        if not open_id and item.get("phone"):
            open_id = cached_open_id(item["phone"])
        rows.append(
            {
                "name": item.get("name") or "",
                "open_id": open_id,
                "levels": list(item.get("levels") or []),
                "resolved": bool(open_id),
            }
        )
    return rows


def upsert_national_recipient(
    *,
    name: str,
    levels: list[str] | None = None,
    orig_name: str = "",
    orig_open_id: str = "",
    open_id: str = "",
    phone: str = "",
) -> tuple[bool, str]:
    clean_name = str(name or "").strip()
    clean_orig_name = str(orig_name or "").strip()
    clean_orig_oid = str(orig_open_id or "").strip()
    clean_oid = str(open_id or "").strip()
    clean_phone = _normalize_phone(phone)
    clean_levels = _normalize_levels(levels or [])
    if not clean_name:
        return False, "请填写姓名"

    current = load_national_recipients()
    prev_item = None
    kept = []
    for item in current:
        is_match = False
        if clean_orig_oid and item.get("open_id") == clean_orig_oid:
            is_match = True
        elif clean_orig_name and item.get("name") == clean_orig_name:
            is_match = True
        elif not clean_orig_name and not clean_orig_oid:
            if (clean_oid and item.get("open_id") == clean_oid) or (item.get("name") == clean_name):
                is_match = True
        if is_match and prev_item is None:
            prev_item = item
            continue
        kept.append(item)

    eff_phone = clean_phone or (str(prev_item.get("phone") or "").strip() if prev_item else "")
    eff_oid = clean_oid or (str(prev_item.get("open_id") or "").strip() if prev_item else "")
    if not eff_oid and not eff_phone:
        return False, "请从员工目录选择人员，或填写 11 位手机号"

    if clean_phone and prev_item and clean_phone != str(prev_item.get("phone") or "").strip() and not clean_oid:
        eff_oid = ""

    kept.append(
        {
            "name": clean_name,
            "phone": eff_phone,
            "open_id": eff_oid,
            "levels": clean_levels,
        }
    )
    save_national_recipients(kept)
    return True, ""


def delete_national_recipient(*, name: str = "", open_id: str = "", phone: str = "") -> bool:
    clean_name = str(name or "").strip()
    clean_oid = str(open_id or "").strip()
    clean_phone = _normalize_phone(phone)
    if not clean_name and not clean_oid and not clean_phone:
        return False
    current = load_national_recipients()
    kept = []
    removed = False
    for item in current:
        match_oid = bool(clean_oid and item.get("open_id") == clean_oid)
        match_name = bool(clean_name and item.get("name") == clean_name)
        match_phone = bool(clean_phone and _normalize_phone(item.get("phone")) == clean_phone)
        if match_oid or (match_name and (not clean_phone or match_phone)) or (not clean_name and match_phone):
            removed = True
            continue
        kept.append(item)
    if removed:
        save_national_recipients(kept)
    return removed


_GENERIC_NAMES = frozenset({
    "",
    "指定接收人",
    "原待办接收人",
    "测试接收人",
    "控制台测试接收人",
    "门店联络人",
    "全国收件人",
    "额外接收人",
    "外部接收人",
    "外部测试账号",
    "系统管理员",
    "TEST",
    "test",
})
_PHONE_LIKE_RE = re.compile(r"^(?:\+?86[- ]?)?1[3-9]\d{9}$")
_MASKED_PHONE_RE = re.compile(r"^1[3-9]\d\*{3,5}\d{3,4}$")


def _clean_mobile_digits(raw: Any) -> str:
    s = re.sub(r"\D+", "", str(raw or ""))
    if len(s) == 13 and s.startswith("86"):
        s = s[2:]
    return s


def _is_generic_or_phone(raw: Any) -> bool:
    txt = str(raw or "").strip()
    if not txt or txt in _GENERIC_NAMES:
        return True
    if txt.startswith("尾号"):
        return True
    return bool(_PHONE_LIKE_RE.match(txt) or _MASKED_PHONE_RE.match(txt))


def _build_person_index(directory: dict | None = None) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]], list[dict]]:
    dir_data = directory if isinstance(directory, dict) else load_directory()
    oid_to_name: dict[str, str] = {}
    phone_to_name: dict[str, str] = {}
    masked_to_names: dict[str, list[str]] = {}
    staff_by_oid: dict[str, dict] = {}
    role_rank = {"全国收件人": 0, "区域服务督导": 1, "区域管理员": 2, "门店售后负责人": 3}

    def _register(name: str, open_id: str, phone: str, *, role_label: str, region: str = "", store_name: str = "") -> None:
        clean_name = str(name or "").strip()
        clean_oid = str(open_id or "").strip()
        clean_ph = _clean_mobile_digits(phone)
        if not clean_oid and clean_ph:
            clean_oid = cached_open_id(clean_ph)
        if _is_generic_or_phone(clean_name):
            return
        if clean_oid and clean_oid not in oid_to_name:
            oid_to_name[clean_oid] = clean_name
        if clean_ph:
            if clean_ph not in phone_to_name:
                phone_to_name[clean_ph] = clean_name
            if len(clean_ph) == 11:
                masked = f"{clean_ph[:3]}****{clean_ph[-4:]}"
                lst = masked_to_names.setdefault(masked, [])
                if clean_name not in lst:
                    lst.append(clean_name)
        if clean_oid:
            cur = staff_by_oid.get(clean_oid)
            if cur is None or role_rank.get(role_label, 9) < role_rank.get(cur["role_label"], 9):
                staff_by_oid[clean_oid] = {
                    "name": clean_name,
                    "open_id": clean_oid,
                    "role_label": role_label,
                    "region": str(region or "").strip(),
                    "store_name": str(store_name or "").strip(),
                }

    try:
        for nr in load_national_recipients():
            _register(
                str(nr.get("name") or ""),
                str(nr.get("open_id") or ""),
                str(nr.get("phone") or ""),
                role_label="全国收件人",
            )
    except Exception:  # noqa: BLE001
        pass

    try:
        from bitable_sync import load_recipients_list

        for rec in load_recipients_list() or []:
            if not isinstance(rec, dict):
                continue
            r_lbl = "区域服务督导" if str(rec.get("role") or "").strip() == "supervisor" else "区域管理员"
            reg_str = "、".join(str(x) for x in (rec.get("regions") or []) if str(x).strip())
            _register(
                str(rec.get("name") or ""),
                str(rec.get("open_id") or ""),
                str(rec.get("phone") or ""),
                role_label=r_lbl,
                region=reg_str,
            )
    except Exception:  # noqa: BLE001
        pass

    for store in dir_data.get("stores") or []:
        if not isinstance(store, dict):
            continue
        s_name = str(store.get("name") or "").strip()
        s_region = str(store.get("region") or "").strip()
        sup = store.get("supervisor") or {}
        if isinstance(sup, dict):
            _register(
                str(sup.get("name") or ""),
                str(sup.get("open_id") or ""),
                str(sup.get("phone") or ""),
                role_label="区域服务督导",
                region=s_region,
                store_name=s_name,
            )
        mgrs = list(store.get("service_managers") or [])
        if isinstance(store.get("service_manager"), dict):
            mgrs.append(store["service_manager"])
        for mgr in mgrs:
            if not isinstance(mgr, dict):
                continue
            _register(
                str(mgr.get("name") or ""),
                str(mgr.get("open_id") or ""),
                str(mgr.get("phone") or ""),
                role_label="门店售后负责人",
                region=s_region,
                store_name=s_name,
            )

    staff_list = sorted(
        staff_by_oid.values(),
        key=lambda x: (role_rank.get(x["role_label"], 9), x["region"], x["name"]),
    )
    return oid_to_name, phone_to_name, masked_to_names, staff_list


def build_staff_directory(directory: dict | None = None) -> list[dict]:
    """返回供前端按姓名搜索选择的去重员工目录（不含明文手机号）。"""
    _, _, _, staff_list = _build_person_index(directory)
    return staff_list


def resolve_person_name(
    *,
    open_id: str = "",
    phone: str = "",
    name: str = "",
    directory: dict | None = None,
) -> str:
    """将 open_id / 手机号 / 脱敏手机号解析为真实用户姓名；严禁返回手机号。"""
    clean_name = str(name or "").strip()
    if not _is_generic_or_phone(clean_name):
        return clean_name

    oid_to_name, phone_to_name, masked_to_names, _ = _build_person_index(directory)
    clean_oid = str(open_id or "").strip()
    if clean_oid and clean_oid in oid_to_name:
        return oid_to_name[clean_oid]

    raw_phone = str(phone or "").strip()
    if _MASKED_PHONE_RE.match(raw_phone):
        cands = masked_to_names.get(raw_phone) or []
        if len(cands) == 1:
            return cands[0]

    clean_ph = _clean_mobile_digits(raw_phone or (clean_name if _PHONE_LIKE_RE.match(clean_name) else ""))
    if clean_ph:
        if clean_ph in phone_to_name:
            return phone_to_name[clean_ph]
        mapped_oid = cached_open_id(clean_ph)
        if mapped_oid and mapped_oid in oid_to_name:
            return oid_to_name[mapped_oid]
        if len(clean_ph) == 11:
            cands = masked_to_names.get(f"{clean_ph[:3]}****{clean_ph[-4:]}") or []
            if len(cands) == 1:
                return cands[0]

    if _MASKED_PHONE_RE.match(clean_name):
        cands = masked_to_names.get(clean_name) or []
        if len(cands) == 1:
            return cands[0]

    return ""
