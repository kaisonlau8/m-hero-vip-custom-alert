#!/usr/bin/env python3
"""监控 VIP 保养提醒控制台；挂掉时通过 HeroClaw 通知指定人。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from dotenv import load_dotenv

load_dotenv(PLUGIN_ROOT / ".env")

from directory_sync import resolve_person_name  # noqa: E402
from feishu_client import (  # noqa: E402
    ensure_text_action_link,
    heroclaw_context,
    resolve_phone_to_open_id,
    send_card_message,
    send_text_message,
    vip_action_link,
    vip_card_buttons,
)
from privacy_utils import mask_sensitive_text  # noqa: E402
from time_utils import beijing_strftime, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

STATE_PATH = PLUGIN_ROOT / ".runtime" / "health-watchdog-state.json"
NOTIFY_RULES_PATH = PLUGIN_ROOT / "data" / "heroclaw_notify_rules.json"
DEFAULT_URL = f"http://{os.getenv('CONSOLE_HOST') or '127.0.0.1'}:{os.getenv('CONSOLE_PORT') or '9002'}/api/vip/status"


def _active_health_rule():
    try:
        from mhero_auth.heroclaw import NotifyConfigStore

        if NOTIFY_RULES_PATH.exists():
            store = NotifyConfigStore("vip", NOTIFY_RULES_PATH)
            return store, store.primary_rule_for_trigger("service_health_alert")
    except Exception:
        pass
    return None, "default"


def _load_state() -> dict:
    if not STATE_PATH.exists():
        return {"healthy": True, "fail_streak": 0, "last_alert_at": 0}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"healthy": True, "fail_streak": 0, "last_alert_at": 0}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _service_token() -> str:
    """SSO service token for the console's /api/vip/status (MHERO_AUTH). Env WATCHDOG_AUTH_TOKEN or a 600 file
    (WATCHDOG_AUTH_TOKEN_FILE). Empty = send nothing (auth disabled / audit)."""
    tok = (os.getenv("WATCHDOG_AUTH_TOKEN") or "").strip()
    path = (os.getenv("WATCHDOG_AUTH_TOKEN_FILE") or "").strip()
    if not tok and path:
        try:
            tok = open(path, encoding="utf-8").read().strip()
        except OSError:
            tok = ""
    return tok


def check_health(url: str, timeout: float = 8.0) -> tuple[bool, str]:
    try:
        headers = {"X-MHero-Token": _service_token()} if _service_token() else {}
        req = urllib.request.Request(url, method="GET", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            data = json.loads(body)
            if not isinstance(data, dict):
                return False, "响应非 JSON 对象"
            return True, "ok"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, str(exc)


def resolve_alert_open_id() -> str | None:
    open_id = (os.getenv("WATCHDOG_OPEN_ID") or "").strip()
    if open_id:
        return open_id
    phone = (os.getenv("WATCHDOG_MOBILE") or os.getenv("ADMIN_MOBILE") or "").strip()
    if not phone:
        phone = "19272720822"  # 刘明轩默认
    return resolve_phone_to_open_id(phone)


def _resolve_alert_recipient() -> tuple[str | None, str]:
    oid = resolve_alert_open_id()
    phone = (os.getenv("WATCHDOG_MOBILE") or os.getenv("ADMIN_MOBILE") or "").strip()
    name = resolve_person_name(open_id=oid or "", phone=phone) or "管理员"
    return oid, name


def maybe_alert(state: dict, *, ok: bool, detail: str, url: str, cooldown_sec: int) -> None:
    now = time.time()
    h_store, h_rule = _active_health_rule()
    if h_rule is None:
        state["healthy"] = bool(ok)
        state["fail_streak"] = 0 if ok else int(state.get("fail_streak") or 0) + 1
        _save_state(state)
        return
    rule_dict = h_rule if isinstance(h_rule, dict) else None
    eff_cooldown = cooldown_sec
    if rule_dict and isinstance(rule_dict.get("trigger_params"), dict) and rule_dict["trigger_params"].get("cooldown_minutes"):
        try:
            eff_cooldown = max(60, int(rule_dict["trigger_params"]["cooldown_minutes"]) * 60)
        except (TypeError, ValueError):
            pass

    wd_buttons = vip_card_buttons(summary_only=True)
    action_url, action_label = vip_action_link("service_health_alert")

    if ok:
        if not state.get("healthy", True):
            # 恢复通知
            oid, admin_name = _resolve_alert_recipient()
            if oid and (rule_dict is None or str(rule_dict.get("delivery_mode") or "notify") in ("notify", "both")):
                with heroclaw_context(
                    system_id="vip",
                    rule_id=(rule_dict or {}).get("id", "vip_service_health"),
                    scene="服务状态恢复通知",
                    event_type="service_health_alert",
                    action_url=action_url,
                    action_label=action_label,
                    buttons=wd_buttons,
                    recipient_name=admin_name,
                    recipient_role="admin",
                ):
                    send_text_message(
                        oid,
                        ensure_text_action_link(
                            f"【VIP 保养提醒】服务已恢复\n恢复时间：{beijing_strftime('%Y-%m-%d %H:%M:%S')}",
                            action_url,
                            action_label,
                        ),
                    )
            print(f"[{beijing_strftime('%Y-%m-%d %H:%M:%S')}] recovered, notified")
        state["healthy"] = True
        state["fail_streak"] = 0
        _save_state(state)
        return

    safe_detail = mask_sensitive_text(detail)
    state["healthy"] = False
    state["fail_streak"] = int(state.get("fail_streak") or 0) + 1
    state["last_error"] = safe_detail
    state["last_fail_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")

    last_alert = float(state.get("last_alert_at") or 0)
    # 连续失败 ≥2 次再告警，且遵守冷却
    if state["fail_streak"] >= 2 and (now - last_alert) >= eff_cooldown:
        oid, admin_name = _resolve_alert_recipient()
        if rule_dict is not None and h_store is not None:
            try:
                from mhero_auth.heroclaw import dispatch_rule_to_recipients

                recips = [{"name": admin_name, "open_id": oid, "role": "admin"}] if oid else []
                res = dispatch_rule_to_recipients(
                    h_store,
                    rule_dict,
                    context={"异常说明": f"{safe_detail}（连续失败 {state['fail_streak']} 次）"},
                    recipients=recips,
                    fallback_send_notify=lambda tgt, _t, body, card: (
                        send_card_message(
                            tgt["open_id"],
                            card,
                            action_url=action_url,
                            action_label=action_label,
                            event_type="service_health_alert",
                        )
                        if card
                        else send_text_message(
                            tgt["open_id"],
                            body,
                            action_url=action_url,
                            action_label=action_label,
                            event_type="service_health_alert",
                        )
                    ),
                    origin_url=action_url,
                    action_url=action_url,
                    action_label=action_label,
                    event_type="service_health_alert",
                    biz_key=f"vip-watchdog:{beijing_strftime('%Y-%m-%d-%H')}",
                )
                if res.get("targets", 0) > 0:
                    state["last_alert_at"] = now
                    print(f"[{beijing_strftime('%Y-%m-%d %H:%M:%S')}] ALERT sent: {safe_detail}")
                else:
                    print(f"[{beijing_strftime('%Y-%m-%d %H:%M:%S')}] ALERT skipped: no targets")
                _save_state(state)
                return
            except Exception:
                pass
        if oid:
            with heroclaw_context(
                system_id="vip",
                rule_id="vip_service_health",
                scene="VIP 服务运行状态提醒",
                event_type="service_health_alert",
                action_url=action_url,
                action_label=action_label,
                buttons=wd_buttons,
                recipient_name=admin_name,
                recipient_role="admin",
            ):
                send_text_message(
                    oid,
                    ensure_text_action_link(
                        "【VIP 保养提醒】服务运行异常\n"
                        f"检测时间：{beijing_strftime('%Y-%m-%d %H:%M:%S')}\n"
                        f"异常原因：{safe_detail}\n"
                        f"连续失败：{state['fail_streak']} 次，请及时核查。",
                        action_url,
                        action_label,
                    ),
                )
            state["last_alert_at"] = now
            print(f"[{beijing_strftime('%Y-%m-%d %H:%M:%S')}] ALERT sent: {safe_detail}")
        else:
            print(f"[{beijing_strftime('%Y-%m-%d %H:%M:%S')}] ALERT skipped: no open_id")
    else:
        print(
            f"[{beijing_strftime('%Y-%m-%d %H:%M:%S')}] unhealthy "
            f"streak={state['fail_streak']}: {safe_detail}"
        )
    _save_state(state)


def main() -> int:
    parser = argparse.ArgumentParser(description="VIP alert health watchdog")
    parser.add_argument("--url", default=os.getenv("WATCHDOG_URL") or DEFAULT_URL)
    parser.add_argument("--interval", type=int, default=int(os.getenv("WATCHDOG_INTERVAL") or "60"))
    parser.add_argument("--cooldown", type=int, default=int(os.getenv("WATCHDOG_COOLDOWN") or "1800"))
    parser.add_argument("--once", action="store_true", help="只探测一次")
    args = parser.parse_args()

    print(f"Watchdog start url={args.url} interval={args.interval}s cooldown={args.cooldown}s")
    while True:
        ok, detail = check_health(args.url)
        state = _load_state()
        maybe_alert(state, ok=ok, detail=detail, url=args.url, cooldown_sec=args.cooldown)
        if args.once:
            return 0 if ok else 1
        time.sleep(max(args.interval, 10))


if __name__ == "__main__":
    raise SystemExit(main())
