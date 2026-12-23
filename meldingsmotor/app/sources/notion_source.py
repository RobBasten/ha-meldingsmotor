"""Notion REST API koppeling voor Taken en Privé Taken."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import aiohttp

from ..db import from_iso, now_tz, to_iso
from ..parser import build_tts_text, parse_inline_tags

log = logging.getLogger("meldingsmotor.notion")

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"


class NotionSource:
    def __init__(self, token: str = "", taken_db_id: str = "", prive_db_id: str = "", tz_name: str = "Europe/Amsterdam"):
        self.token = (token or "").strip()
        self.taken_db_id = (taken_db_id or "").strip()
        self.prive_db_id = (prive_db_id or "").strip()
        self.tz_name = tz_name

    def configure(self, token: str, taken_db_id: str, prive_db_id: str) -> None:
        self.token = (token or "").strip()
        self.taken_db_id = (taken_db_id or "").strip()
        self.prive_db_id = (prive_db_id or "").strip()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }

    async def fetch_reminders(self, cat_def: dict[str, Any], days_ahead: int = 3) -> list[dict[str, Any]]:
        if not self.token:
            return []
        out: list[dict[str, Any]] = []
        dbs = []
        if self.taken_db_id:
            dbs.append(("Taken", self.taken_db_id, "Onderwerp", False))
        if self.prive_db_id:
            dbs.append(("Privé Taken", self.prive_db_id, "Naam", True))

        now_dt = now_tz(self.tz_name)
        start_day = now_dt.strftime("%Y-%m-%d")
        end_day = (now_dt + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
            for label, db_id, title_prop, has_uitgevoerd in dbs:
                filters: list[dict[str, Any]] = [
                    {"property": "Gereed", "checkbox": {"equals": False}},
                    {"property": "Lopend", "checkbox": {"equals": False}},
                    {"property": "Planning", "date": {"on_or_after": start_day}},
                    {"property": "Planning", "date": {"on_or_before": end_day}},
                ]
                if has_uitgevoerd:
                    filters.append({"property": "Uitgevoerd", "status": {"does_not_equal": "Gereed"}})

                body = {"filter": {"and": filters}, "page_size": 100}
                url = f"{NOTION_API}/databases/{db_id}/query"
                async with sess.post(url, headers=self._headers(), json=body) as resp:
                    if resp.status != 200:
                        txt = await resp.text()
                        raise RuntimeError(f"Notion {label} fout ({resp.status}): {txt[:200]}")
                    payload = await resp.json()

                for page in payload.get("results", []):
                    props = page.get("properties") or {}
                    raw_title = _extract_title(props.get(title_prop))
                    if not raw_title:
                        continue
                    summary = _extract_rich_text(props.get("Samenvatting"))[:200]
                    tags = parse_inline_tags(raw_title + " " + summary)
                    if tags.skip:
                        continue

                    plan_start = ((props.get("Planning") or {}).get("date") or {}).get("start")
                    if not plan_start:
                        continue

                    has_time = "T" in plan_start
                    urgentie = ((props.get("Urgentie") or {}).get("select") or {}).get("name") or ""
                    # Alleen taken met een concreet tijdstip in Planning, of met expliciete tag/Urgentie Hoog
                    if not has_time and not (tags.mode or tags.interval_min or urgentie == "Hoog"):
                        continue

                    if has_time:
                        ev_dt = from_iso(plan_start, self.tz_name)
                    else:
                        d = from_iso(plan_start, self.tz_name)
                        ev_dt = d.replace(hour=8, minute=30, second=0, microsecond=0) if d else None

                    if not ev_dt:
                        continue
                    ev_dt = ev_dt.astimezone(ZoneInfo(self.tz_name))
                    if ev_dt < now_dt - timedelta(minutes=30):
                        continue

                    lead = tags.lead_min if tags.lead_min is not None else int(cat_def["lead_min"])
                    due_dt = ev_dt - timedelta(minutes=lead)
                    if due_dt < now_dt - timedelta(minutes=15):
                        due_dt = now_dt

                    clean_title = parse_inline_tags(raw_title).clean_text
                    mode = tags.mode or cat_def["mode"]
                    hhmm = ev_dt.strftime("%H:%M")
                    msg = f"Notion {label} ({hhmm})" + (f" · {urgentie}" if urgentie else "")

                    out.append(
                        {
                            "source": "notion",
                            "category": "notion",
                            "external_id": f"notion:{page['id']}:{ev_dt.strftime('%Y%m%d%H%M')}",
                            "external_meta": {"page_id": page["id"], "db": label, "has_uitgevoerd": has_uitgevoerd},
                            "title": clean_title,
                            "message": msg,
                            "tts_text": build_tts_text(clean_title, "notion"),
                            "mode": mode,
                            "due_at": to_iso(due_dt),
                            "event_at": to_iso(ev_dt),
                            "interval_min": tags.interval_min or int(cat_def["interval_min"]),
                            "max_repeats": tags.max_repeats or int(cat_def["max_repeats"]),
                            "snooze_min": tags.snooze_min or int(cat_def["snooze_min"]),
                            "ignore_quiet": tags.ignore_quiet if tags.ignore_quiet is not None else bool(cat_def["ignore_quiet"]),
                        }
                    )
        return out

    async def complete_page(self, page_id: str, has_uitgevoerd: bool = False) -> bool:
        if not self.token or not page_id:
            return False
        props: dict[str, Any] = {"Gereed": {"checkbox": True}}
        if has_uitgevoerd:
            props["Uitgevoerd"] = {"status": {"name": "Gereed"}}
        url = f"{NOTION_API}/pages/{page_id}"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.patch(url, headers=self._headers(), json={"properties": props}) as resp:
                if resp.status >= 400:
                    log.warning("Notion pagina afronden mislukt (%s)", resp.status)
                    return False
                return True


def _extract_title(prop: Optional[dict[str, Any]]) -> str:
    if not prop:
        return ""
    return "".join(p.get("plain_text", "") for p in prop.get("title", [])).strip()


def _extract_rich_text(prop: Optional[dict[str, Any]]) -> str:
    if not prop:
        return ""
    return "".join(p.get("plain_text", "") for p in prop.get("rich_text", [])).strip()
