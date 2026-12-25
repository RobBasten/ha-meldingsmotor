"""Notion REST API koppeling (versie 2025-09-03 met data_sources) voor Taken, Kleine acties en Privé Taken."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import aiohttp

from ..db import DEFAULT_NOTION_TYPE_MODES, from_iso, now_tz, to_iso
from ..parser import build_tts_text, parse_inline_tags

log = logging.getLogger("meldingsmotor.notion")

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
ROUTINE_SKIP_TITLES = {"r&d", "reserve"}


class NotionSource:
    def __init__(
        self,
        token: str = "",
        taken_db_id: str = "",
        prive_db_id: str = "",
        kleine_acties_db_id: str = "",
        tz_name: str = "Europe/Amsterdam",
    ):
        self.token = (token or "").strip()
        self.taken_db_id = (taken_db_id or "").strip()
        self.prive_db_id = (prive_db_id or "").strip()
        self.kleine_acties_db_id = (kleine_acties_db_id or "").strip()
        self.tz_name = tz_name
        self._resolved_ds: dict[str, str] = {}

    def configure(self, token: str, taken_db_id: str, prive_db_id: str, kleine_acties_db_id: str = "") -> None:
        self.token = (token or "").strip()
        self.taken_db_id = (taken_db_id or "").strip()
        self.prive_db_id = (prive_db_id or "").strip()
        self.kleine_acties_db_id = (kleine_acties_db_id or "").strip()
        self._resolved_ds.clear()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }

    async def _query_source(self, sess: aiohttp.ClientSession, raw_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Accepteert zowel een data_source_id als een database_id (lost database_id automatisch op)."""
        ds_id = self._resolved_ds.get(raw_id, raw_id)
        url = f"{NOTION_API}/data_sources/{ds_id}/query"
        async with sess.post(url, headers=self._headers(), json=body) as resp:
            if resp.status == 200:
                return await resp.json()
            if resp.status == 404 and raw_id not in self._resolved_ds:
                # Mogelijk is een database_id opgegeven i.p.v. een data_source_id → haal eerste data_source op
                async with sess.get(f"{NOTION_API}/databases/{raw_id}", headers=self._headers()) as dresp:
                    if dresp.status == 200:
                        db_obj = await dresp.json()
                        sources = db_obj.get("data_sources") or []
                        if sources and sources[0].get("id"):
                            ds_id = sources[0]["id"]
                            self._resolved_ds[raw_id] = ds_id
                            async with sess.post(f"{NOTION_API}/data_sources/{ds_id}/query", headers=self._headers(), json=body) as r2:
                                if r2.status == 200:
                                    return await r2.json()
                                txt2 = await r2.text()
                                raise RuntimeError(f"Notion query fout ({r2.status}): {txt2[:200]}")
            txt = await resp.text()
            raise RuntimeError(f"Notion fout ({resp.status}): {txt[:200]}")

    async def fetch_reminders(
        self,
        cat_def: dict[str, Any],
        days_ahead: int = 3,
        type_modes: Optional[dict[str, str]] = None,
    ) -> list[dict[str, Any]]:
        if not self.token:
            return []
        resolved_type_modes = _normalize_type_modes(type_modes)
        out: list[dict[str, Any]] = []
        # (label, id, title_prop, has_lopend, has_uitgevoerd, date_only_all)
        dbs: list[tuple[str, str, str, bool, bool, bool]] = []
        if self.taken_db_id:
            dbs.append(("Taken", self.taken_db_id, "Onderwerp", True, False, False))
        if self.kleine_acties_db_id:
            dbs.append(("Kleine acties", self.kleine_acties_db_id, "Onderwerp", False, False, True))
        if self.prive_db_id:
            dbs.append(("Privé Taken", self.prive_db_id, "Naam", True, True, False))

        now_dt = now_tz(self.tz_name)
        start_day = now_dt.strftime("%Y-%m-%d")
        end_day = (now_dt + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

        errors: list[str] = []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
            for label, db_id, title_prop, has_lopend, has_uitgevoerd, date_only_all in dbs:
                filters: list[dict[str, Any]] = [
                    {"property": "Gereed", "checkbox": {"equals": False}},
                    {"property": "Planning", "date": {"on_or_after": start_day}},
                    {"property": "Planning", "date": {"on_or_before": end_day}},
                ]
                if has_lopend:
                    filters.append({"property": "Lopend", "checkbox": {"equals": False}})
                if has_uitgevoerd:
                    filters.append({"property": "Uitgevoerd", "status": {"does_not_equal": "Gereed"}})

                body = {"filter": {"and": filters}, "page_size": 100}
                try:
                    payload = await self._query_source(sess, db_id, body)
                except Exception as exc:
                    log.warning("Notion %s sync fout: %s", label, exc)
                    errors.append(f"{label}: {exc}")
                    continue

                for page in payload.get("results", []):
                    props = page.get("properties") or {}
                    raw_title = _extract_title(props.get(title_prop))
                    if not raw_title:
                        continue
                    if raw_title.strip().lower() in ROUTINE_SKIP_TITLES:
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
                    is_herinnering = raw_title.strip().lower().startswith("herinnering")
                    # Taken met concreet tijdstip altijd; datum-only bij Kleine acties, Urgentie Hoog, 'Herinnering...' of tag
                    if not has_time and not (date_only_all or is_herinnering or tags.mode or tags.interval_min or urgentie == "Hoog"):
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
                    notion_type = ((props.get("Type") or {}).get("select") or {}).get("name") or ""
                    if not notion_type and label == "Kleine acties":
                        notion_type = "Kleine acties"
                    mode = tags.mode or _resolve_mode_for_type(notion_type, resolved_type_modes, cat_def["mode"])
                    if mode == "geen":
                        continue
                    hhmm = ev_dt.strftime("%H:%M")
                    type_part = f" · {notion_type}" if notion_type and notion_type != label else ""
                    msg = f"Notion {label}{type_part} ({hhmm})" + (f" · {urgentie}" if urgentie else "")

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
        if errors and len(errors) == len(dbs):
            raise RuntimeError("; ".join(errors))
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


def _normalize_type_modes(raw: Optional[dict[str, str]]) -> dict[str, str]:
    merged = dict(DEFAULT_NOTION_TYPE_MODES)
    if isinstance(raw, dict):
        for k, v in raw.items():
            val = str(v or "").strip().lower()
            if val in ("stem", "alarm", "stil", "geen"):
                merged[str(k).strip()] = val
    return merged


def _resolve_mode_for_type(notion_type: str, type_modes: dict[str, str], fallback: str) -> str:
    if notion_type:
        low = notion_type.strip().lower()
        for k, v in type_modes.items():
            if k != "_overig" and k.strip().lower() == low:
                return v
    return type_modes.get("_overig") or fallback
