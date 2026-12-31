"""飞书 API 客户端 — HeroClaw 认证、手机号解析、卡片消息。"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

try:
    from mhero_auth.heroclaw import (
        HeroClawClient,
        current_heroclaw_context as _ctx_meta,
        heroclaw_context,
        is_heroclaw_enabled,
    )
except ImportError:  # pragma: no cover
    HeroClawClient = None  # type: ignore[assignment]
    is_heroclaw_enabled = lambda: False  # type: ignore[assignment]
    _heroclaw_ctx = threading.local()

    @contextmanager
    def heroclaw_context(**meta):
        prev = getattr(_heroclaw_ctx, "meta", {})
        _heroclaw_ctx.meta = {**prev, **{k: v for k, v in meta.items() if v is not None}}
        try:
            yield
        finally:
            _heroclaw_ctx.meta = prev

    def _ctx_meta() -> dict:
        return dict(getattr(_heroclaw_ctx, "meta", {}) or {})

try:
    from mhero_auth.heroclaw import (
        build_card_action_blocks as _shared_build_action_blocks,
        ensure_card_action_button as _shared_ensure_card_button,
        ensure_text_action_link as _shared_ensure_text_link,
        normalize_card_buttons as _shared_normalize_buttons,
        resolve_action_link as _shared_resolve_action_link,
    )
except ImportError:  # pragma: no cover
    _shared_build_action_blocks = None  # type: ignore[assignment]
    _shared_ensure_card_button = None  # type: ignore[assignment]
    _shared_ensure_text_link = None  # type: ignore[assignment]
    _shared_normalize_buttons = None  # type: ignore[assignment]
    _shared_resolve_action_link = None  # type: ignore[assignment]

from privacy_utils import mask_phone, mask_sensitive_text  # noqa: E402
from time_utils import beijing_strftime, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

BASE_URL = "https://open.feishu.cn/open-apis"
DEFAULT_PUBLIC_BASE_URL = "https://sso-after-sales.m-hero.com"
ACTION_LABEL_STORE = "查看本店 VIP 车辆"
ACTION_LABEL_OVERVIEW = "前往 VIP 概览"
ACTION_LABEL_SUMMARY = "查看 VIP 保养明细"
DEFAULT_VIP_ACTION_LABEL = ACTION_LABEL_SUMMARY


def _vip_app_base_url() -> str:
    vip_override = (os.getenv("VIP_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if vip_override:
        if vip_override.endswith("/vip"):
            return vip_override
        return f"{vip_override}/vip"
    root = (
        os.getenv("MHERO_PUBLIC_BASE_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or DEFAULT_PUBLIC_BASE_URL
    ).strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
    if root.endswith("/vip"):
        return root
    return f"{root}/vip"


def _normalize_buttons(buttons: list[dict] | None) -> list[dict[str, str]]:
    if not buttons:
        return []
    if _shared_normalize_buttons is not None:
        return _shared_normalize_buttons(buttons)
    out: list[dict[str, str]] = []
    for item in buttons:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        label = str(item.get("label") or item.get("text") or "查看详情").strip() or "查看详情"
        raw_type = str(item.get("type") or "default").strip().lower()
        btn_type = "danger" if raw_type in ("danger", "red") else ("primary" if raw_type == "primary" else "default")
        out.append({"label": label, "url": url, "type": btn_type})
    return out


def _make_url_button(label: str, url: str, btn_type: str = "primary") -> dict:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": btn_type,
        "url": url,
        "multi_url": {
            "url": url,
            "pc_url": url,
            "android_url": url,
            "ios_url": url,
        },
    }


def _apply_card_buttons(card: dict, buttons: list[dict] | None) -> dict:
    out = copy.deepcopy(card) if isinstance(card, dict) else {}
    norm = _normalize_buttons(buttons)
    if not norm:
        return out
    elems = out.get("elements")
    if not isinstance(elems, list):
        elems = []
        out["elements"] = elems
    if any(isinstance(el, dict) and el.get("tag") in ("action", "button") for el in elems):
        return out
    if _shared_build_action_blocks is not None:
        blocks = _shared_build_action_blocks(norm, max_per_row=3)
    else:
        blocks = [
            {
                "tag": "action",
                "actions": [_make_url_button(b["label"], b["url"], b["type"]) for b in norm],
            }
        ]
    insert_idx = len(elems) - 1 if (elems and isinstance(elems[-1], dict) and elems[-1].get("tag") == "note") else len(elems)
    for offset, block in enumerate(blocks):
        elems.insert(insert_idx + offset, block)
    return out


def vip_card_buttons(
    *,
    store_code: str = "",
    summary_only: bool = False,
    action_url: str = "",
    action_label: str = "",
) -> list[dict[str, str]]:
    """构造 VIP 保养提醒 HeroClaw 交互卡片按钮列表。

    - 单店 VIP 卡片（有 store_code 且非汇总）：[查看本店 VIP 车辆](primary) + [前往 VIP 概览](default)
    - 汇总 / 无门店编码 / 守护通知：[查看 VIP 保养明细](primary)
    """
    base = _vip_app_base_url()
    clean_code = str(store_code or "").strip().upper()
    if clean_code and not summary_only:
        store_url = f"{base}/stores/{quote(clean_code, safe='')}"
        primary_label = str(action_label or "").strip() or ACTION_LABEL_STORE
        return [
            {"label": primary_label, "url": store_url, "type": "primary"},
            {"label": ACTION_LABEL_OVERVIEW, "url": f"{base}/", "type": "default"},
        ]
    vip_override = (os.getenv("VIP_PUBLIC_BASE_URL") or "").strip()
    summary_url = (
        str(action_url or "").strip()
        or vip_override
        or f"{base}/"
    )
    summary_label = str(action_label or "").strip() or ACTION_LABEL_SUMMARY
    return [{"label": summary_label, "url": summary_url, "type": "primary"}]


def vip_action_link(
    event_type: str = "",
    *,
    action_url: str = "",
    action_label: str = "",
    store_code: str = "",
) -> tuple[str, str]:
    """解析 VIP 保养提醒业务页面深链接与按钮文案（兼容 MHERO_PUBLIC_BASE_URL 与 VIP_PUBLIC_BASE_URL）。"""
    clean_code = str(store_code or "").strip().upper()
    default_label = ACTION_LABEL_STORE if clean_code else ACTION_LABEL_SUMMARY
    eff_label = str(action_label or "").strip() or default_label
    explicit_url = str(action_url or "").strip()
    if explicit_url:
        if explicit_url.startswith(("http://", "https://")):
            return explicit_url, eff_label
        root = (
            os.getenv("MHERO_PUBLIC_BASE_URL")
            or os.getenv("PUBLIC_BASE_URL")
            or DEFAULT_PUBLIC_BASE_URL
        ).strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
        return f"{root}/{explicit_url.lstrip('/')}", eff_label

    base = _vip_app_base_url()
    if clean_code:
        return f"{base}/stores/{quote(clean_code, safe='')}", eff_label

    vip_override = (os.getenv("VIP_PUBLIC_BASE_URL") or "").strip()
    if vip_override:
        return vip_override, eff_label

    return f"{base}/", eff_label


def ensure_text_action_link(text: str, action_url: str, action_label: str = DEFAULT_VIP_ACTION_LABEL) -> str:
    if _shared_ensure_text_link is not None:
        return _shared_ensure_text_link(text, action_url, action_label)
    raw = str(text or "")
    url = str(action_url or "").strip()
    if not url or url in raw:
        return raw
    label = str(action_label or "").strip() or DEFAULT_VIP_ACTION_LABEL
    base = raw.rstrip()
    return f"{base}\n{label}：{url}" if base else f"{label}：{url}"


def ensure_card_action_button(card: dict, action_url: str, action_label: str = DEFAULT_VIP_ACTION_LABEL) -> dict:
    if _shared_ensure_card_button is not None:
        return _shared_ensure_card_button(card, action_url, action_label)
    out = copy.deepcopy(card) if isinstance(card, dict) else {}
    url = str(action_url or "").strip()
    label = str(action_label or "").strip() or DEFAULT_VIP_ACTION_LABEL
    if not url:
        return out
    elems = out.get("elements")
    if not isinstance(elems, list):
        elems = []
        out["elements"] = elems
    if any(isinstance(el, dict) and el.get("tag") in ("action", "button") for el in elems):
        return out
    btn = {
        "tag": "action",
        "actions": [
            {
                "tag": "button",
                "type": "primary",
                "text": {"tag": "plain_text", "content": label},
                "url": url,
            }
        ],
    }
    if elems and isinstance(elems[-1], dict) and elems[-1].get("tag") == "note":
        elems.insert(len(elems) - 1, btn)
    else:
        elems.append(btn)
    return out

_token_cache: dict = {"token": None, "expires_at": 0}
_recipients_cache_path = Path(__file__).resolve().parent.parent / "config" / "recipients.json"
_phone_to_open_id: dict = {}


def _get_app_credentials() -> tuple[str, str]:
    app_id = os.getenv("APP_ID", "")
    app_secret = os.getenv("APP_SECRET", "")
    if not app_id or not app_secret:
        raise RuntimeError("缺少 APP_ID 或 APP_SECRET，请在 .env 中配置")
    return app_id, app_secret


def get_tenant_token() -> str:
    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["token"]

    app_id, app_secret = _get_app_credentials()
    resp = requests.post(
        f"{BASE_URL}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败: {data}")

    _token_cache["token"] = data["tenant_access_token"]
    _token_cache["expires_at"] = time.time() + data.get("expire", 7200) - 300
    return _token_cache["token"]


def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {get_tenant_token()}"}


def _load_recipients_cache() -> None:
    global _phone_to_open_id
    if _recipients_cache_path.exists():
        with open(_recipients_cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            _phone_to_open_id = {
                e["phone"]: e["open_id"] for e in data.get("entries", []) if e.get("phone") and e.get("open_id")
            }


def _save_recipients_cache() -> None:
    entries = [
        {
            "phone": k,
            "open_id": v,
            "resolved_at": beijing_strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        }
        for k, v in _phone_to_open_id.items()
    ]
    _recipients_cache_path.parent.mkdir(parents=True, exist_ok=True)
    with open(_recipients_cache_path, "w", encoding="utf-8") as f:
        json.dump(
            {"last_updated": beijing_strftime("%Y-%m-%d"), "entries": entries},
            f,
            ensure_ascii=False,
            indent=2,
        )


def cached_open_id(phone: str) -> str:
    """只读本地缓存，不请求飞书。"""
    phone = phone.lstrip("+").replace("-", "").replace(" ", "")
    if phone.startswith("86") and len(phone) == 13:
        phone = phone[2:]
    if not phone:
        return ""
    if not _phone_to_open_id:
        _load_recipients_cache()
    return str(_phone_to_open_id.get(phone) or "")


def resolve_phone_to_open_id(phone: str) -> str | None:
    phone = phone.lstrip("+").replace("-", "").replace(" ", "")
    if phone.startswith("86") and len(phone) == 13:
        phone = phone[2:]
    if not _phone_to_open_id:
        _load_recipients_cache()
    if phone in _phone_to_open_id:
        return _phone_to_open_id[phone]

    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            oid = HeroClawClient("vip").resolve_phones([phone]).get(phone)
            if oid:
                _phone_to_open_id[phone] = oid
                _save_recipients_cache()
                return oid
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] HeroClaw 解析手机号 {mask_phone(phone)} 异常，回退直连: {mask_sensitive_text(exc)}")

    resp = requests.post(
        f"{BASE_URL}/contact/v3/users/batch_get_id?user_id_type=open_id",
        headers=_auth_headers(),
        json={"mobiles": [phone], "emails": [], "include_resigned": False},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        print(f"[WARN] 解析手机号 {mask_phone(phone)} 失败: {mask_sensitive_text(data.get('msg'))}")
        return None

    user_list = data.get("data", {}).get("user_list", [])
    if not user_list:
        print(f"[WARN] 手机号 {mask_phone(phone)} 未找到飞书用户")
        return None

    open_id = user_list[0].get("user_id") or user_list[0].get("open_id")
    if open_id:
        _phone_to_open_id[phone] = open_id
        _save_recipients_cache()
    return open_id


def _resolved_recipient_name(open_id: str, meta: dict) -> str:
    raw = str(meta.get("recipient_name") or "").strip()
    if raw and raw not in ("指定接收人", "原待办接收人", "测试接收人", "控制台测试接收人", "系统管理员", "TEST"):
        return raw
    try:
        from directory_sync import resolve_person_name

        found = resolve_person_name(open_id=open_id, name=raw)
        if found:
            return found
    except Exception:  # noqa: BLE001
        pass
    return raw


def send_card_message(
    open_id: str,
    card: dict,
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
    buttons: list[dict] | None = None,
) -> dict | None:
    meta = _ctx_meta()
    eff_event = str(event_type or meta.get("event_type") or "").strip()
    eff_store_code = str(meta.get("store_code") or "").strip().upper()
    eff_buttons = _normalize_buttons(buttons if buttons is not None else meta.get("buttons"))
    if not eff_buttons:
        eff_buttons = vip_card_buttons(
            store_code=eff_store_code,
            summary_only=(eff_event == "service_health_alert"),
            action_url=str(action_url or meta.get("action_url") or ""),
            action_label=str(action_label or meta.get("action_label") or ""),
        )
    eff_url, eff_label = vip_action_link(
        eff_event,
        store_code="" if eff_event == "service_health_alert" else eff_store_code,
        action_url=str(action_url or meta.get("action_url") or (eff_buttons[0]["url"] if eff_buttons else "")),
        action_label=str(action_label or meta.get("action_label") or (eff_buttons[0]["label"] if eff_buttons else "")),
    )
    eff_card = _apply_card_buttons(card, eff_buttons)
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            res = HeroClawClient("vip").send_card(
                open_id,
                eff_card,
                scene=str(meta.get("scene") or "VIP 客户保养招揽跟进提醒"),
                rule_id=str(meta.get("rule_id") or "vip_maintenance_due"),
                event_type=eff_event,
                action_url=eff_url,
                action_label=eff_label,
                buttons=eff_buttons,
                recipient_name=_resolved_recipient_name(open_id, meta),
                recipient_role=str(meta.get("recipient_role") or ""),
                region=str(meta.get("region") or ""),
                store_code=eff_store_code,
                store_name=str(meta.get("store_name") or ""),
                biz_key=str(meta.get("biz_key") or ""),
            )
            return (res.get("notify_result") or {"message_id": res.get("message_id", "om_heroclaw")}) if res.get("notify_ok") else None
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] HeroClaw 发送 VIP 卡片失败: {exc}")
            return None
    return _send_message(open_id, msg_type="interactive", content=json.dumps(eff_card))


def send_text_message(
    open_id: str,
    text: str,
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
    buttons: list[dict] | None = None,
) -> dict | None:
    meta = _ctx_meta()
    eff_event = str(event_type or meta.get("event_type") or "").strip()
    eff_store_code = str(meta.get("store_code") or "").strip().upper()
    eff_buttons = _normalize_buttons(buttons if buttons is not None else meta.get("buttons"))
    if not eff_buttons:
        eff_buttons = vip_card_buttons(
            store_code=eff_store_code,
            summary_only=(eff_event == "service_health_alert"),
            action_url=str(action_url or meta.get("action_url") or ""),
            action_label=str(action_label or meta.get("action_label") or ""),
        )
    eff_url, eff_label = vip_action_link(
        eff_event,
        store_code="" if eff_event == "service_health_alert" else eff_store_code,
        action_url=str(action_url or meta.get("action_url") or (eff_buttons[0]["url"] if eff_buttons else "")),
        action_label=str(action_label or meta.get("action_label") or (eff_buttons[0]["label"] if eff_buttons else "")),
    )
    eff_text = ensure_text_action_link(mask_sensitive_text(text), eff_url, eff_label)
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            res = HeroClawClient("vip").send_text(
                open_id,
                eff_text,
                scene=str(meta.get("scene") or "VIP 服务运行状态提醒"),
                rule_id=str(meta.get("rule_id") or "vip_service_health"),
                event_type=eff_event,
                action_url=eff_url,
                action_label=eff_label,
                buttons=eff_buttons,
                recipient_name=_resolved_recipient_name(open_id, meta),
                recipient_role=str(meta.get("recipient_role") or "admin"),
                region=str(meta.get("region") or ""),
                store_code=eff_store_code,
                store_name=str(meta.get("store_name") or ""),
                biz_key=str(meta.get("biz_key") or ""),
            )
            return (res.get("notify_result") or {"message_id": res.get("message_id", "om_heroclaw")}) if res.get("notify_ok") else None
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] HeroClaw 发送文本失败: {exc}")
            return None
    return _send_message(open_id, msg_type="text", content=json.dumps({"text": eff_text}))


def patch_card_message(message_id: str, card: dict) -> dict | None:
    """更新已发送的交互卡片内容。"""
    if not message_id:
        return None
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            res = HeroClawClient("vip").patch_card(message_id, card, scene="督导确认已提醒门店闭环")
            return (res.get("data") or {"message_id": message_id}) if res.get("ok") else None
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] HeroClaw 更新卡片失败: {exc}")
            return None
    try:
        resp = requests.patch(
            f"{BASE_URL}/im/v1/messages/{message_id}",
            headers={**_auth_headers(), "Content-Type": "application/json"},
            json={"content": json.dumps(card)},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            print(f"[ERROR] 更新卡片失败: {data.get('msg')}")
            return None
        return data.get("data")
    except requests.RequestException as e:
        print(f"[ERROR] 更新卡片异常: {e}")
        return None


def _send_message(open_id: str, msg_type: str, content: str) -> dict | None:
    try:
        resp = requests.post(
            f"{BASE_URL}/im/v1/messages?receive_id_type=open_id",
            headers={**_auth_headers(), "Content-Type": "application/json"},
            json={"receive_id": open_id, "msg_type": msg_type, "content": content},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            print(f"[ERROR] 发送消息失败: {data.get('msg')}")
            return None
        return data.get("data")
    except requests.RequestException as e:
        print(f"[ERROR] 发送消息异常: {e}")
        return None


def _card_body_lines(payload: dict) -> str:
    fields = [
        ("门店名称", payload.get("store_name", "")),
        ("门店编码", payload.get("store_code", "")),
        ("区域", payload.get("region", "")),
        ("VIN", payload.get("vin", "")),
        ("姓名", payload.get("name", "")),
        ("客户类别", payload.get("customer_category", "")),
        ("VIP 级别", payload.get("vip_level", "")),
        ("VIP 属性", payload.get("vip_attrs", "")),
        ("车系", payload.get("series", "")),
        ("售后车系", payload.get("aftersales_series", "")),
        ("任务类型", payload.get("task_type", "")),
        ("任务状态", payload.get("task_status", "")),
        ("用车人", payload.get("driver_name", "")),
        ("车主", payload.get("owner_name", "")),
        ("下次预约时间", payload.get("next_appointment_at", "")),
        ("到期日期", payload.get("due_at", "")),
        ("创建日期", payload.get("created_at", "")),
        ("任务编码", payload.get("task_code", "")),
    ]
    return "\n".join(
        f"**{k}**：{mask_sensitive_text(v)}"
        for k, v in fields
        if v not in (None, "")
    )


def build_vip_alert_card(
    payload: dict,
    *,
    role: str = "",
    tracking_record_id: str = "",
    confirmed: bool = False,
    confirmed_at: str = "",
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict] | None = None,
) -> dict:
    """构建 VIP 保养提醒卡片：单店附 [查看本店 VIP 车辆]+[前往 VIP 概览]，汇总附 [查看 VIP 保养明细]。"""
    eff_store_code = str(payload.get("store_code") or "").strip().upper()
    eff_buttons = (
        _normalize_buttons(buttons)
        if buttons is not None
        else vip_card_buttons(
            store_code=eff_store_code,
            action_url=action_url,
            action_label=action_label,
        )
    )
    lines = _card_body_lines(payload)
    elements: list[dict] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": lines}},
    ]

    is_supervisor = (role or "").strip() == "supervisor"
    if is_supervisor and confirmed:
        stamp = confirmed_at or beijing_strftime("%Y-%m-%d %H:%M:%S")
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**跟踪状态**：已提醒门店（确认于 {stamp}）",
                },
            }
        )
        if eff_buttons:
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        _make_url_button(b["label"], b["url"], b["type"])
                        for b in eff_buttons
                    ],
                }
            )
        elements.append(
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": "闭环已确认 · 猛士售后智能管理 · HeroClaw",
                    }
                ],
            }
        )
    elif is_supervisor and tracking_record_id:
        cb_val = {
            "action": "store_reminded",
            "record_id": str(tracking_record_id),
            "task_code": str(payload.get("task_code") or ""),
            "vin": str(payload.get("vin") or ""),
            "name": str(payload.get("name") or ""),
            "store_code": eff_store_code,
            "store_name": str(payload.get("store_name") or ""),
            "region": str(payload.get("region") or ""),
        }
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "请电话提醒门店跟进后，点击下方按钮完成闭环。",
                },
            }
        )
        sup_actions: list[dict] = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "已提醒门店"},
                "type": "primary",
                "value": cb_val,
                "behaviors": [
                    {
                        "type": "callback",
                        "value": cb_val,
                    }
                ],
            }
        ]
        for b in eff_buttons:
            sup_actions.append(_make_url_button(b["label"], b["url"], "default"))
        elements.append({"tag": "action", "actions": sup_actions})
        elements.append(
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": "同一任务编码仅提醒一次 · 督导闭环 · 猛士售后智能管理 · HeroClaw",
                    }
                ],
            }
        )
    else:
        if eff_buttons:
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        _make_url_button(b["label"], b["url"], b["type"])
                        for b in eff_buttons
                    ],
                }
            )
        elements.append(
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": "同一任务编码仅提醒一次 · 猛士售后智能管理 · HeroClaw",
                    }
                ],
            }
        )

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "VIP 客户保养提醒"},
            "template": "green" if confirmed else "orange",
        },
        "elements": elements,
    }
