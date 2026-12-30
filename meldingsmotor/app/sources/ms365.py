"""Microsoft Graph (Outlook-agenda + Microsoft To Do) via OAuth2 Device Code Flow."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import aiohttp

from ..db import from_iso, now_tz, to_iso
from ..parser import build_tts_text, parse_inline_tags

log = logging.getLogger("meldingsmotor.ms365")

SCOPES = "offline_access Calendars.Read Tasks.ReadWrite Mail.Read User.Read"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
PKCE_REDIRECT_URI = "http://localhost"


class MS365Client:
    def __init__(self, token_path: Path, client_id: str = "", tenant_id: str = "common", tz_name: str = "Europe/Amsterdam"):
        self.token_path = Path(token_path)
        self.client_id = (client_id or "").strip()
        self.tenant_id = (tenant_id or "common").strip() or "common"
        self.tz_name = tz_name
        self._token_data: dict[str, Any] = self._load_token()
        self._pending_device: Optional[dict[str, Any]] = None
        self._pending_pkce: Optional[dict[str, str]] = None

    def configure(self, client_id: str, tenant_id: str) -> None:
        self.client_id = (client_id or "").strip()
        self.tenant_id = (tenant_id or "common").strip() or "common"

    def _auth_base(self) -> str:
        return f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0"

    def _load_token(self) -> dict[str, Any]:
        if self.token_path.exists():
            try:
                return json.loads(self.token_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_token(self, data: dict[str, Any]) -> None:
        self._token_data = data
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def status(self) -> dict[str, Any]:
        has_token = bool(self._token_data.get("refresh_token"))
        return {
            "configured": bool(self.client_id),
            "connected": has_token,
            "account": self._token_data.get("account", ""),
            "pending_device": self._pending_device,
        }

    def disconnect(self) -> None:
        self._token_data = {}
        self._pending_device = None
        self._pending_pkce = None
        if self.token_path.exists():
            try:
                self.token_path.unlink()
            except Exception:
                pass

    def start_pkce_flow(self) -> dict[str, str]:
        """Start OAuth2 Authorization Code + PKCE flow (werkt met Microsoft 365 Security Defaults)."""
        if not self.client_id:
            raise ValueError("Vul eerst de Microsoft 365 Client ID in bij Instellingen.")
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(16)
        self._pending_pkce = {"verifier": verifier, "state": state}
        params = urllib.parse.urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": PKCE_REDIRECT_URI,
                "response_mode": "query",
                "scope": SCOPES,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "prompt": "select_account",
            }
        )
        return {
            "auth_url": f"{self._auth_base()}/authorize?{params}",
            "redirect_uri": PKCE_REDIRECT_URI,
            "state": state,
        }

    async def exchange_pkce_code(self, code_or_url: str) -> dict[str, Any]:
        """Wisselt een geplakte redirect-URL (http://localhost/?code=...) of losse code in voor tokens."""
        if not self.client_id or not self._pending_pkce:
            raise ValueError("Start eerst de aanmelding via 'Koppel Microsoft 365 (aanbevolen)'.")
        raw = (code_or_url or "").strip()
        code = raw
        if "code=" in raw:
            parsed = urllib.parse.urlparse(raw)
            qs = urllib.parse.parse_qs(parsed.query)
            code = (qs.get("code") or [""])[0]
        if not code:
            raise ValueError("Geen geldige code gevonden in de geplakte URL.")

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.post(
                f"{self._auth_base()}/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": self.client_id,
                    "code": code,
                    "redirect_uri": PKCE_REDIRECT_URI,
                    "code_verifier": self._pending_pkce["verifier"],
                    "scope": SCOPES,
                },
            ) as resp:
                body = await resp.json()
                if resp.status != 200 or not body.get("access_token"):
                    raise RuntimeError(body.get("error_description") or str(body))
                token_data = {
                    "access_token": body["access_token"],
                    "refresh_token": body.get("refresh_token", ""),
                    "expires_at": time.time() + int(body.get("expires_in", 3600)) - 60,
                }
                try:
                    async with sess.get(
                        f"{GRAPH_BASE}/me?$select=displayName,mail,userPrincipalName",
                        headers={"Authorization": f"Bearer {token_data['access_token']}"},
                    ) as me_r:
                        if me_r.status == 200:
                            me = await me_r.json()
                            token_data["account"] = me.get("mail") or me.get("userPrincipalName") or me.get("displayName", "")
                except Exception:
                    pass
                self._save_token(token_data)
                self._pending_pkce = None
                return {"status": "connected", "account": token_data.get("account", "")}

    async def start_device_flow(self) -> dict[str, Any]:
        if not self.client_id:
            raise ValueError("Vul eerst de Microsoft 365 Client ID in bij Instellingen.")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.post(
                f"{self._auth_base()}/devicecode",
                data={"client_id": self.client_id, "scope": SCOPES},
            ) as resp:
                body = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(body.get("error_description") or str(body))
        self._pending_device = {
            "user_code": body["user_code"],
            "device_code": body["device_code"],
            "verification_uri": body.get("verification_uri", "https://microsoft.com/devicelogin"),
            "expires_at": time.time() + int(body.get("expires_in", 900)),
            "interval": int(body.get("interval", 5)),
            "message": body.get("message", ""),
        }
        return {
            "user_code": self._pending_device["user_code"],
            "verification_uri": self._pending_device["verification_uri"],
            "message": self._pending_device["message"],
        }

    async def poll_device_flow(self) -> dict[str, Any]:
        if not self._pending_device:
            return {"status": "idle"}
        if time.time() > self._pending_device["expires_at"]:
            self._pending_device = None
            return {"status": "expired"}

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.post(
                f"{self._auth_base()}/token",
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": self.client_id,
                    "device_code": self._pending_device["device_code"],
                },
            ) as resp:
                body = await resp.json()
                if resp.status == 200 and body.get("access_token"):
                    token_data = {
                        "access_token": body["access_token"],
                        "refresh_token": body.get("refresh_token", ""),
                        "expires_at": time.time() + int(body.get("expires_in", 3600)) - 60,
                    }
                    # Haal gebruikersnaam op voor duidelijke status
                    try:
                        async with sess.get(
                            f"{GRAPH_BASE}/me?$select=displayName,mail,userPrincipalName",
                            headers={"Authorization": f"Bearer {token_data['access_token']}"},
                        ) as me_r:
                            if me_r.status == 200:
                                me = await me_r.json()
                                token_data["account"] = me.get("mail") or me.get("userPrincipalName") or me.get("displayName", "")
                    except Exception:
                        pass
                    self._save_token(token_data)
                    self._pending_device = None
                    return {"status": "connected", "account": token_data.get("account", "")}

                err = body.get("error", "")
                if err in ("authorization_pending", "slow_down"):
                    return {"status": "pending"}
                self._pending_device = None
                return {"status": "error", "error": body.get("error_description") or err}

    async def get_access_token(self) -> Optional[str]:
        if not self.client_id or not self._token_data.get("refresh_token"):
            return None
        if self._token_data.get("access_token") and time.time() < float(self._token_data.get("expires_at", 0)):
            return self._token_data["access_token"]

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.post(
                f"{self._auth_base()}/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": self.client_id,
                    "refresh_token": self._token_data["refresh_token"],
                    "scope": SCOPES,
                },
            ) as resp:
                body = await resp.json()
                if resp.status != 200 or not body.get("access_token"):
                    log.error("MS365 token vernieuwen mislukt (%s): %s", resp.status, body.get("error_description") or body)
                    return None
                updated = dict(self._token_data)
                updated["access_token"] = body["access_token"]
                if body.get("refresh_token"):
                    updated["refresh_token"] = body["refresh_token"]
                updated["expires_at"] = time.time() + int(body.get("expires_in", 3600)) - 60
                self._save_token(updated)
                return updated["access_token"]

    async def fetch_calendar_reminders(self, cat_def: dict[str, Any], days_ahead: int = 3) -> list[dict[str, Any]]:
        token = await self.get_access_token()
        if not token:
            return []

        now_dt = now_tz(self.tz_name)
        start_iso = (now_dt - timedelta(minutes=30)).astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (now_dt + timedelta(days=days_ahead)).astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = (
            f"{GRAPH_BASE}/me/calendarView?startDateTime={start_iso}&endDateTime={end_iso}"
            "&$top=100&$select=id,subject,start,end,isAllDay,isCancelled,location,bodyPreview,showAs"
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Prefer": f'outlook.timezone="{self.tz_name}"',
        }
        items: list[dict[str, Any]] = []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
            async with sess.get(url, headers=headers) as resp:
                if resp.status != 200:
                    txt = await resp.text()
                    raise RuntimeError(f"Outlook-agenda fout ({resp.status}): {txt[:200]}")
                data = await resp.json()

        tz = ZoneInfo(self.tz_name)
        for ev in data.get("value", []):
            if ev.get("isCancelled"):
                continue
            raw_subject = (ev.get("subject") or "").strip()
            if not raw_subject:
                continue
            tags = parse_inline_tags(raw_subject + " " + (ev.get("bodyPreview") or "")[:200])
            if tags.skip:
                continue
            # Hele-dag afspraken standaard overslaan, tenzij expliciet getagd ([stem] of [alarm])
            if ev.get("isAllDay") and not (tags.mode or tags.interval_min):
                continue

            start_str = (ev.get("start") or {}).get("dateTime")
            if not start_str:
                continue
            ev_dt = from_iso(start_str, self.tz_name)
            if not ev_dt:
                continue
            ev_dt = ev_dt.astimezone(tz)
            if ev_dt < now_dt - timedelta(minutes=15):
                continue

            lead = tags.lead_min if tags.lead_min is not None else int(cat_def["lead_min"])
            due_dt = ev_dt - timedelta(minutes=lead)

            title = parse_inline_tags(raw_subject).clean_text
            loc = ((ev.get("location") or {}).get("displayName") or "").strip()
            hhmm = ev_dt.strftime("%H:%M")
            msg = f"Start om {hhmm}" + (f" · {loc}" if loc else "")
            mode = tags.mode or cat_def["mode"]

            items.append(
                {
                    "source": "outlook",
                    "category": "outlook",
                    "external_id": f"ms365_cal:{ev['id']}:{ev_dt.strftime('%Y%m%d%H%M')}",
                    "external_meta": {"graph_event_id": ev["id"]},
                    "title": title,
                    "message": msg,
                    "tts_text": build_tts_text(title, "outlook", event_time_hhmm=hhmm, lead_min=lead),
                    "mode": mode,
                    "due_at": to_iso(due_dt),
                    "event_at": to_iso(ev_dt),
                    "interval_min": tags.interval_min or int(cat_def["interval_min"]),
                    "max_repeats": tags.max_repeats or int(cat_def["max_repeats"]),
                    "snooze_min": tags.snooze_min or int(cat_def["snooze_min"]),
                    "ignore_quiet": tags.ignore_quiet if tags.ignore_quiet is not None else bool(cat_def["ignore_quiet"]),
                }
            )
        return items

    async def fetch_todo_reminders(self, cat_def: dict[str, Any], days_ahead: int = 3) -> list[dict[str, Any]]:
        token = await self.get_access_token()
        if not token:
            return []

        now_dt = now_tz(self.tz_name)
        horizon = now_dt + timedelta(days=days_ahead)
        headers = {"Authorization": f"Bearer {token}"}
        items: list[dict[str, Any]] = []

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
            async with sess.get(f"{GRAPH_BASE}/me/todo/lists?$top=50", headers=headers) as resp:
                if resp.status != 200:
                    txt = await resp.text()
                    raise RuntimeError(f"Microsoft To Do lijsten fout ({resp.status}): {txt[:200]}")
                lists = (await resp.json()).get("value", [])

            for lst in lists:
                list_id = lst.get("id")
                list_name = lst.get("displayName", "Taken")
                if not list_id:
                    continue
                url = f"{GRAPH_BASE}/me/todo/lists/{list_id}/tasks?$filter=status ne 'completed'&$top=100"
                async with sess.get(url, headers=headers) as tresp:
                    if tresp.status != 200:
                        continue
                    tasks = (await tresp.json()).get("value", [])

                for t in tasks:
                    raw_title = (t.get("title") or "").strip()
                    if not raw_title:
                        continue
                    body_txt = ((t.get("body") or {}).get("content") or "")[:200]
                    tags = parse_inline_tags(raw_title + " " + body_txt)
                    if tags.skip:
                        continue

                    rem_dt = None
                    if t.get("isReminderOn") and (t.get("reminderDateTime") or {}).get("dateTime"):
                        rem_dt = _parse_graph_dt(t["reminderDateTime"], self.tz_name)
                    elif (t.get("dueDateTime") or {}).get("dateTime"):
                        due_only = _parse_graph_dt(t["dueDateTime"], self.tz_name)
                        if due_only:
                            # To Do dueDateTime staat vaak op 00:00 → zet standaard op 08:30 lokale tijd
                            if due_only.hour == 0 and due_only.minute == 0:
                                due_only = due_only.replace(hour=8, minute=30)
                            rem_dt = due_only

                    if not rem_dt or rem_dt > horizon:
                        continue
                    if rem_dt < now_dt - timedelta(days=7):
                        continue

                    title = parse_inline_tags(raw_title).clean_text
                    mode = tags.mode or cat_def["mode"]
                    items.append(
                        {
                            "source": "todo",
                            "category": "todo",
                            "external_id": f"ms365_todo:{t['id']}",
                            "external_meta": {"list_id": list_id, "task_id": t["id"], "list_name": list_name},
                            "title": title,
                            "message": f"Microsoft To Do ({list_name})",
                            "tts_text": build_tts_text(title, "todo"),
                            "mode": mode,
                            "due_at": to_iso(rem_dt),
                            "event_at": to_iso(rem_dt),
                            "interval_min": tags.interval_min or int(cat_def["interval_min"]),
                            "max_repeats": tags.max_repeats or int(cat_def["max_repeats"]),
                            "snooze_min": tags.snooze_min or int(cat_def["snooze_min"]),
                            "ignore_quiet": tags.ignore_quiet if tags.ignore_quiet is not None else bool(cat_def["ignore_quiet"]),
                        }
                    )
        return items

    async def fetch_offerte_draft_reminders(self, cat_def: dict[str, Any]) -> list[dict[str, Any]]:
        """Leest Outlook-map Concepten (Drafts) en filtert offerte-concepten om te beoordelen."""
        token = await self.get_access_token()
        if not token:
            return []

        now_dt = now_tz(self.tz_name)
        headers = {"Authorization": f"Bearer {token}"}
        url = (
            f"{GRAPH_BASE}/me/mailFolders/Drafts/messages?$top=50"
            "&$select=id,subject,bodyPreview,hasAttachments,createdDateTime,lastModifiedDateTime,toRecipients"
            "&$expand=attachments($select=name)"
        )
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
            async with sess.get(url, headers=headers) as resp:
                if resp.status in (401, 403):
                    raise PermissionError("Mail.Read ontbreekt — koppel Microsoft 365 eenmalig opnieuw")
                if resp.status != 200:
                    txt = await resp.text()
                    raise RuntimeError(f"Outlook Concepten fout ({resp.status}): {txt[:200]}")
                messages = (await resp.json()).get("value", [])

        items: list[dict[str, Any]] = []
        for m in messages:
            raw_subject = (m.get("subject") or "").strip()
            body_preview = (m.get("bodyPreview") or "").strip()
            att_names = [
                str(a.get("name") or "").strip()
                for a in (m.get("attachments") or [])
                if a.get("name")
            ]
            if not is_offerte_draft(raw_subject, body_preview, att_names):
                continue

            tags = parse_inline_tags(raw_subject + " " + body_preview[:200])
            if tags.skip:
                continue

            title = parse_inline_tags(raw_subject).clean_text if raw_subject else "Offerte-concept zonder onderwerp"
            created_raw = m.get("createdDateTime") or m.get("lastModifiedDateTime")
            created_dt = from_iso(created_raw, self.tz_name) if created_raw else None
            if not created_dt:
                created_dt = now_dt
            else:
                created_dt = created_dt.astimezone(ZoneInfo(self.tz_name))

            to_list = m.get("toRecipients") or []
            recipient = ""
            if to_list:
                ea = (to_list[0] or {}).get("emailAddress") or {}
                recipient = (ea.get("name") or ea.get("address") or "").strip()
            msg_txt = "Outlook Concepten" + (f" · aan {recipient}" if recipient else "")
            mode = tags.mode or cat_def["mode"]

            items.append(
                {
                    "source": "offerte",
                    "category": "offerte",
                    "external_id": f"ms365_draft:{m['id']}",
                    "external_meta": {"draft_id": m["id"], "attachments": att_names[:5]},
                    "title": title,
                    "message": msg_txt,
                    "tts_text": build_tts_text(title, "offerte"),
                    "mode": mode,
                    "due_at": to_iso(created_dt),
                    "event_at": to_iso(created_dt),
                    "interval_min": tags.interval_min or int(cat_def["interval_min"]),
                    "max_repeats": tags.max_repeats or int(cat_def["max_repeats"]),
                    "snooze_min": tags.snooze_min or int(cat_def["snooze_min"]),
                    "ignore_quiet": tags.ignore_quiet if tags.ignore_quiet is not None else bool(cat_def["ignore_quiet"]),
                }
            )
        return items

    async def complete_todo_task(self, list_id: str, task_id: str) -> bool:
        token = await self.get_access_token()
        if not token or not list_id or not task_id:
            return False
        url = f"{GRAPH_BASE}/me/todo/lists/{list_id}/tasks/{task_id}"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.patch(url, headers=headers, json={"status": "completed"}) as resp:
                if resp.status >= 400:
                    log.warning("To Do taak afronden mislukt (%s)", resp.status)
                    return False
                return True


def is_offerte_draft(subject: str, body_preview: str = "", attachment_names: Optional[list[str]] = None) -> bool:
    """Bepaalt of een Outlook-concept een te beoordelen offerte-concept is."""
    subj_low = (subject or "").lower()
    if "offerte" in subj_low:
        return True
    for name in attachment_names or []:
        nlow = (name or "").lower()
        if "offerte" in nlow or "dnr2011" in nlow or "dnr 2011" in nlow or "dnr_2011" in nlow:
            return True
    body_low = (body_preview or "").lower()
    if "offerte" in body_low and "dnr" in body_low:
        return True
    return False


def _parse_graph_dt(obj: dict[str, Any], tz_name: str) -> Optional[datetime]:
    dt_str = (obj or {}).get("dateTime")
    if not dt_str:
        return None
    tz_raw = (obj or {}).get("timeZone") or "UTC"
    # Strip subseconden langer dan 6 cijfers (Graph geeft soms 7 cijfers)
    if "." in dt_str:
        base, frac = dt_str.split(".", 1)
        frac_digits = "".join(ch for ch in frac if ch.isdigit())[:6]
        rest = frac[len(frac_digits):].lstrip("0123456789")
        dt_str = f"{base}.{frac_digits}{rest}"
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    except Exception:
        return None
    target_tz = ZoneInfo(tz_name)
    if dt.tzinfo is None:
        if tz_raw.upper() == "UTC":
            dt = dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(target_tz)
        else:
            try:
                dt = dt.replace(tzinfo=ZoneInfo(tz_raw)).astimezone(target_tz)
            except Exception:
                dt = dt.replace(tzinfo=target_tz)
    else:
        dt = dt.astimezone(target_tz)
    return dt
