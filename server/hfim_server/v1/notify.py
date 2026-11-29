# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Notifier of Server API v1: one message per ended Submission, to the
target the Member set once with `PUT /v1/notify` (`hfim remote notify`).

Telegram is the one target kind. The bot token is the Member's, when they
sent one, else the Server's own (FIM_TELEGRAM_BOT_TOKEN). The API base URL
is FIM_TELEGRAM_API (default https://api.telegram.org): the Server
administration sets it, never a client.
"""
import logging
import os
import urllib.parse
import urllib.request
from typing import Dict, Optional

log = logging.getLogger("hfim_server.v1.notify")


def check_target(body: Dict) -> Dict:
    tg = (body or {}).get("telegram")
    if not isinstance(tg, dict) or not str(tg.get("chat_id") or "").strip():
        raise ValueError("a notify target is {telegram: {chat_id, bot_token?}}")
    out = {"chat_id": str(tg["chat_id"]).strip()}
    if tg.get("bot_token"):
        out["bot_token"] = str(tg["bot_token"]).strip()
    return {"telegram": out}


def message(sid: str, end: Dict) -> str:
    lines = [f"hfim: Submission {sid} {end.get('state')}"]
    for cid, c in (end.get("campaigns") or {}).items():
        lines.append(f"  {cid}: {c.get('state')}")
    if end.get("reason"):
        lines.append(str(end["reason"])[:300])
    return "\n".join(lines)


def submission_ended(ledger, member: str, sid: str, end: Dict) -> Optional[int]:
    target = ledger.notify_target(member)
    if not target or "telegram" not in target:
        return None
    tg = target["telegram"]
    token = tg.get("bot_token") or os.environ.get("FIM_TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        ledger.event(sid, "log", {"line": "notify: no Telegram bot token on this Server"})
        return None
    base = os.environ.get("FIM_TELEGRAM_API", "https://api.telegram.org").rstrip("/")
    data = urllib.parse.urlencode({"chat_id": tg["chat_id"],
                                   "text": message(sid, end)}).encode()
    req = urllib.request.Request(f"{base}/bot{token}/sendMessage", data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except Exception as exc:  # noqa: BLE001
        log.warning("Telegram notify for %s failed: %s", sid, exc)
        return None
