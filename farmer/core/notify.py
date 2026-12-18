"""Optional Telegram sniper alerts & task lifecycle notifications (stdlib only, fail-open)."""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request

from .api import SSL_CONTEXT


def is_configured() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send_telegram(text: str) -> bool:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id or os.environ.get("FARMER_OFFLINE") == "1":
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8, context=SSL_CONTEXT) as resp:
            data = json.load(resp)
            return bool(data.get("ok"))
    except Exception:
        return False


def format_opportunity_alert(row: dict) -> str:
    tax_note = f" | Tax {row['tax_pct']:.1f}%" if row.get("tax_pct", 0) > 0 else ""
    mono = "MONOPOLY" if row.get("fee_monopoly", True) else f"CHEAPER {row.get('cheapest_sibling_fee_pct')}%"
    ta_sig = row.get("ta_signal") or row.get("entry_setup") or "NEUTRAL"
    ta_sum = row.get("ta_summary") or ""
    return (
        f"<b>1-BIN SNIPER [{row.get('tier', 'A')}] {row.get('symbol', '?')}/SOL</b> ({mono})\n"
        f"Score: <b>{row.get('score', 0):.0f}/100</b> | Ratio: <b>{row.get('fee_binstep_ratio', 0):.2f}x</b> "
        f"({row.get('bin_step_bps', 0)}bps / {row.get('base_fee_pct', 0):.2f}%)\n"
        f"IL Breakeven: <b>{row.get('il_breakeven_min', 999):.1f} min [{row.get('il_breakeven_grade', 'SLOW')}]</b> | "
        f"Yield 1h: <b>{row.get('est_yield_1h_pct', 0):.1f}%</b>\n"
        f"Near-Bin ±3 TVL: <b>${row.get('near_bin3_tvl_usd', 0):,.0f}</b> (Share {row.get('your_share_pct', 0):.1f}%)\n"
        f"TA: <b>{ta_sig}</b> {f'({ta_sum})' if ta_sum else ''}\n"
        f"MC: ${row.get('mcap_usd', 0)/1e6:.2f}M | Vol 5m: ${row.get('vol_5m_usd', 0):,.0f} | "
        f"Vol 1h: ${row.get('vol_1h_usd', 0):,.0f}{tax_note}\n"
        f"Pool: <code>{row.get('pool', '')}</code>"
    )
