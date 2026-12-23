"""Lichtgewicht pure-Python ICS-kalenderparser (snelle Outlook-kalender fallback zonder Entra-app)."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import aiohttp

from ..db import now_tz, to_iso
from ..parser import build_tts_text, parse_inline_tags

log = logging.getLogger("meldingsmotor.ics")

WINDOWS_TZ_MAP = {
    "W. Europe Standard Time": "Europe/Amsterdam",
    "Central European Standard Time": "Europe/Amsterdam",
    "Romance Standard Time": "Europe/Amsterdam",
    "GMT Standard Time": "Europe/London",
    "UTC": "UTC",
}


def unfold_ics(text: str) -> list[str]:
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for line in raw_lines:
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def parse_ics_datetime(val: str, params: str, tz_name: str) -> tuple[Optional[datetime], bool]:
    """Geeft (datetime in lokale tz, is_all_day) terug."""
    val = val.strip()
    tz = ZoneInfo(tz_name)
    if "VALUE=DATE" in params.upper() or re.fullmatch(r"\d{8}", val):
        try:
            d = datetime.strptime(val[:8], "%Y%m%d").replace(tzinfo=tz)
            return d, True
        except Exception:
            return None, True

    m_tz = re.search(r"TZID=([^;:]+)", params, re.IGNORECASE)
    src_tz_name = None
    if m_tz:
        raw_tz = m_tz.group(1).strip().strip('"')
        src_tz_name = WINDOWS_TZ_MAP.get(raw_tz, raw_tz)

    try:
        if val.endswith("Z"):
            dt = datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
            return dt, False
        dt = datetime.strptime(val[:15], "%Y%m%dT%H%M%S")
        if src_tz_name:
            try:
                return dt.replace(tzinfo=ZoneInfo(src_tz_name)).astimezone(tz), False
            except Exception:
                pass
        return dt.replace(tzinfo=tz), False
    except Exception:
        return None, False


def _unescape_ics(s: str) -> str:
    return s.replace("\\n", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\").strip()


def _expand_simple_rrule(start_dt: datetime, rrule: str, win_start: datetime, win_end: datetime) -> list[datetime]:
    """Basisondersteuning voor DAILY en WEEKLY RRULE binnen het venster."""
    parts = {}
    for seg in rrule.split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            parts[k.upper()] = v.upper()
    freq = parts.get("FREQ")
    interval = max(1, int(parts.get("INTERVAL", "1")))
    until_dt = None
    if "UNTIL" in parts:
        until_dt, _ = parse_ics_datetime(parts["UNTIL"], "", str(start_dt.tzinfo or "Europe/Amsterdam"))

    if freq not in ("DAILY", "WEEKLY"):
        return [start_dt] if win_start <= start_dt <= win_end else []

    step = timedelta(days=interval if freq == "DAILY" else 7 * interval)
    occ: list[datetime] = []
    cur = start_dt
    # Spring snel naar voren als start_dt ver in het verleden ligt
    if cur < win_start:
        diff_days = (win_start - cur).days
        step_days = step.days
        jumps = max(0, (diff_days // step_days) - 1)
        cur = cur + timedelta(days=jumps * step_days)

    guard = 0
    while cur <= win_end and guard < 400:
        guard += 1
        if until_dt and cur > until_dt:
            break
        if cur >= win_start:
            occ.append(cur)
        cur += step
    return occ


def parse_ics_events(ics_text: str, cat_def: dict[str, Any], tz_name: str = "Europe/Amsterdam",
                     now_dt: Optional[datetime] = None, days_ahead: int = 3) -> list[dict[str, Any]]:
    now_dt = now_dt or now_tz(tz_name)
    win_start = now_dt - timedelta(minutes=15)
    win_end = now_dt + timedelta(days=days_ahead)

    lines = unfold_ics(ics_text)
    in_event = False
    cur: dict[str, Any] = {}
    reminders: list[dict[str, Any]] = []

    for line in lines:
        if line == "BEGIN:VEVENT":
            in_event = True
            cur = {}
            continue
        if line == "END:VEVENT" and in_event:
            in_event = False
            if str(cur.get("STATUS", "")).upper() == "CANCELLED":
                continue
            raw_summary = _unescape_ics(cur.get("SUMMARY", ""))
            if not raw_summary or "DTSTART_VAL" not in cur:
                continue
            start_dt, is_all_day = parse_ics_datetime(cur["DTSTART_VAL"], cur.get("DTSTART_PARAMS", ""), tz_name)
            if not start_dt:
                continue

            desc = _unescape_ics(cur.get("DESCRIPTION", ""))[:200]
            tags = parse_inline_tags(raw_summary + " " + desc)
            if tags.skip:
                continue
            if is_all_day and not (tags.mode or tags.interval_min):
                continue

            if cur.get("RRULE"):
                occ_list = _expand_simple_rrule(start_dt, cur["RRULE"], win_start, win_end)
            else:
                occ_list = [start_dt] if win_start <= start_dt <= win_end else []

            uid = cur.get("UID") or raw_summary
            loc = _unescape_ics(cur.get("LOCATION", ""))
            lead = tags.lead_min if tags.lead_min is not None else int(cat_def["lead_min"])
            clean_title = parse_inline_tags(raw_summary).clean_text
            mode = tags.mode or cat_def["mode"]

            for ev_dt in occ_list:
                due_dt = ev_dt - timedelta(minutes=lead)
                if due_dt < now_dt - timedelta(minutes=15):
                    due_dt = now_dt
                hhmm = ev_dt.strftime("%H:%M")
                msg = f"Start om {hhmm}" + (f" · {loc}" if loc else "")
                reminders.append(
                    {
                        "source": "outlook",
                        "category": "outlook",
                        "external_id": f"ics:{uid}:{ev_dt.strftime('%Y%m%d%H%M')}",
                        "external_meta": {"ics_uid": uid},
                        "title": clean_title,
                        "message": msg,
                        "tts_text": build_tts_text(clean_title, "outlook", event_time_hhmm=hhmm, lead_min=lead),
                        "mode": mode,
                        "due_at": to_iso(due_dt),
                        "event_at": to_iso(ev_dt),
                        "interval_min": tags.interval_min or int(cat_def["interval_min"]),
                        "max_repeats": tags.max_repeats or int(cat_def["max_repeats"]),
                        "snooze_min": tags.snooze_min or int(cat_def["snooze_min"]),
                        "ignore_quiet": tags.ignore_quiet if tags.ignore_quiet is not None else bool(cat_def["ignore_quiet"]),
                    }
                )
            continue

        if not in_event or ":" not in line:
            continue
        key_part, val = line.split(":", 1)
        if ";" in key_part:
            key, params = key_part.split(";", 1)
        else:
            key, params = key_part, ""
        key = key.upper()
        if key == "DTSTART":
            cur["DTSTART_VAL"] = val
            cur["DTSTART_PARAMS"] = params
        elif key in ("SUMMARY", "DESCRIPTION", "LOCATION", "UID", "STATUS", "RRULE"):
            cur[key] = val

    return reminders


async def fetch_ics_reminders(ics_url: str, cat_def: dict[str, Any], tz_name: str = "Europe/Amsterdam",
                              days_ahead: int = 3) -> list[dict[str, Any]]:
    if not ics_url:
        return []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
        async with sess.get(ics_url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"ICS-feed fout ({resp.status})")
            text = await resp.text()
    return parse_ics_events(text, cat_def, tz_name=tz_name, days_ahead=days_ahead)
