"""同步「参与考核特约店清单」，并读写本系统全国收件人。"""

from __future__ import annotations

import json
import os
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


def _directory_config() -> tuple[str, str, str]:
    app_token = os.getenv("DIRECTORY_BITABLE_APP_TOKEN", "").strip()
    table_id = os.getenv("DIRECTORY_TABLE_ID", "").strip()
    view_id = os.getenv("DIRECTORY_VIEW_ID", "").strip()
    if not app_token or not table_id:
        raise RuntimeError("缺少 DIRECTORY_BITABLE_APP_TOKEN 或 DIRECTORY_TABLE_ID")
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


def load_directory() -> dict:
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
    return data


def load_sync_state() -> dict:
    if not SYNC_STATE_PATH.exists():
        return {}
    try:
        with open(SYNC_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def sync_directory() -> dict:
    records = _fetch_records()
    stores, missing = records_to_stores(records)
    if not stores:
        raise RuntimeError("参与考核特约店清单未返回有效门店")
    regions = sorted({s["region"] for s in stores if s.get("region")})
    synced_at = beijing_strftime("%Y-%m-%d %H:%M:%S")
    DIRECTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DIRECTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {"synced_at": synced_at, "stores": stores, "regions": regions},
            f,
            ensure_ascii=False,
            indent=2,
        )
    for label in missing:
        print(f"[directory-sync] 无售后负责人: {label}")
    result = {
        "ok": True,
        "synced_at": synced_at,
        "record_count": len(records),
        "store_count": len(stores),
        "region_count": len(regions),
        "missing_manager_count": len(missing),
    }
    SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(SYNC_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[directory-sync] 门店 {result['store_count']} 家，区域 {result['region_count']} 个")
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
        rows.append({**item, "open_id": open_id, "resolved": bool(open_id)})
    return rows
