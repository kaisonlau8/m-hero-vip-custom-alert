"""DMS 数据中台客户端（VIP 保养提醒系统读取保养提醒任务数据）。

优先热读本地共享中台目录（MHERO_DMS_DATA_DIR），未挂载或需触发实时同步时调用
DMS 数据同步控制台接口（MHERO_DMS_URL，默认 http://127.0.0.1:9003）。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from time_utils import beijing_now, ensure_beijing_tz

ensure_beijing_tz()

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent

_CACHE: dict[str, Any] = {"sig": None, "payload": None}


def _dms_url() -> str:
    return (os.getenv("MHERO_DMS_URL") or "http://127.0.0.1:9003").strip().rstrip("/")


def _dms_token() -> str:
    return (os.getenv("MHERO_DMS_TOKEN") or "").strip()


def _headers(*, json_body: bool = False) -> dict[str, str]:
    h: dict[str, str] = {"Accept": "application/json"}
    tok = _dms_token()
    if tok:
        h["X-MHero-Token"] = tok
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _candidate_data_dirs() -> list[Path]:
    raw = (os.getenv("MHERO_DMS_DATA_DIR") or "").strip()
    if raw:
        return [Path(raw).expanduser()]
    return [
        PLUGIN_ROOT.parent / "报表项目" / "data" / "dms_hub",
        PLUGIN_ROOT.parent / "mhero_district_form" / "data" / "dms_hub",
        Path("/home/ubuntu/m-hero-run/data/dms-hub"),
    ]


def resolve_data_dir() -> Path | None:
    raw = (os.getenv("MHERO_DMS_DATA_DIR") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.exists() else p
    for cand in _candidate_data_dirs():
        if cand.is_dir():
            return cand
    return None


def _read_local_reminders() -> dict[str, Any] | None:
    d = resolve_data_dir()
    if d is None:
        return None
    f = d / "maintenance_reminders.json"
    if not f.is_file():
        return None
    try:
        st = f.stat()
    except OSError:
        return None
    sig = (str(f), st.st_mtime_ns, st.st_size)
    if _CACHE["sig"] == sig and isinstance(_CACHE["payload"], dict):
        return _CACHE["payload"]
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("records"), list):
            _CACHE["sig"] = sig
            _CACHE["payload"] = data
            return data
    except Exception:
        return None
    return None


def _is_fresh(synced_at: str, max_age_minutes: float) -> bool:
    if not synced_at:
        return False
    if max_age_minutes <= 0:
        return True
    try:
        dt = datetime.strptime(synced_at[:19], "%Y-%m-%d %H:%M:%S")
        age_sec = (beijing_now().replace(tzinfo=None) - dt).total_seconds()
        return 0 <= age_sec <= max_age_minutes * 60.0
    except ValueError:
        return False


def _http_get_json(path: str, *, timeout: float = 10.0) -> dict[str, Any]:
    url = f"{_dms_url()}{path}"
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(path: str, body: dict[str, Any], *, timeout: float = 600.0) -> dict[str, Any]:
    url = f"{_dms_url()}{path}"
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=_headers(json_body=True), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_json = json.loads(exc.read().decode("utf-8", errors="replace"))
            detail = str(err_json.get("error") or err_json.get("message") or "")
        except Exception:
            detail = str(exc)
        raise RuntimeError(f"保养提醒数据更新失败（HTTP {exc.code}）：{detail or exc.reason}") from exc


def request_hub_sync(*, if_stale_minutes: float = 0.0, timeout: float = 600.0) -> dict[str, Any]:
    """通知 DMS 数据同步控制台刷新保养提醒任务并等待完成。"""
    res = _http_post_json(
        "/api/v1/sync",
        {
            "dataset": "maintenance_reminders",
            "wait": True,
            "if_stale_minutes": if_stale_minutes,
        },
        timeout=timeout,
    )
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or res.get("message") or "保养提醒数据同步未成功"))
    return res


def get_hub_status() -> dict[str, Any]:
    local = _read_local_reminders()
    online = False
    remote_meta: dict[str, Any] = {}
    try:
        health = _http_get_json("/healthz", timeout=1.5)
        online = bool(health.get("ok"))
        ds = (health.get("datasets") or {}).get("maintenance_reminders") or {}
        if isinstance(ds, dict):
            remote_meta = ds
    except Exception:
        online = local is not None

    if local is not None:
        records = local.get("records") or []
        synced_at = str(local.get("synced_at") or "")
        return {
            "online": online,
            "ready": True,
            "synced_at": synced_at,
            "snapshot_date": str(local.get("snapshot_date") or (synced_at[:10] if synced_at else "")),
            "record_count": int(local.get("record_count") if local.get("record_count") is not None else len(records)),
        }

    if remote_meta.get("ready"):
        return {
            "online": online,
            "ready": True,
            "synced_at": str(remote_meta.get("synced_at") or ""),
            "snapshot_date": str(remote_meta.get("snapshot_date") or ""),
            "record_count": int(remote_meta.get("record_count") or 0),
        }

    return {
        "online": online,
        "ready": False,
        "synced_at": "",
        "snapshot_date": "",
        "record_count": 0,
    }


def _read_remote_reminders() -> dict[str, Any] | None:
    try:
        remote = _http_get_json("/api/v1/datasets/maintenance_reminders", timeout=20.0)
        if isinstance(remote, dict) and isinstance(remote.get("records"), list):
            return remote
    except Exception:
        return None
    return None


def fetch_maintenance_reminders(
    *,
    force_refresh: bool = False,
    max_age_minutes: float = 360.0,
) -> dict[str, Any]:
    """读取最新保养提醒任务列表；当数据超过新鲜期且 max_age_minutes > 0 时请求同步（失败即报错，绝不静默复用过期快照）。"""
    if force_refresh:
        request_hub_sync(if_stale_minutes=0.0)
        _CACHE["sig"] = None
        refreshed = _read_local_reminders() or _read_remote_reminders()
        if refreshed is not None:
            return refreshed
        raise RuntimeError("暂无可用的保养提醒任务数据")

    current = _read_local_reminders()
    if current is None:
        current = _read_remote_reminders()

    if current is not None and (
        max_age_minutes <= 0
        or _is_fresh(str(current.get("synced_at") or ""), max_age_minutes)
    ):
        return current

    if max_age_minutes > 0:
        request_hub_sync(if_stale_minutes=max_age_minutes)
        _CACHE["sig"] = None
        refreshed = _read_local_reminders() or _read_remote_reminders()
        if refreshed is not None:
            return refreshed

    raise RuntimeError("暂无可用的保养提醒任务数据")
