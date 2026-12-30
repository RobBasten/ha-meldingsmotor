"""Hoofdproces van de HA Add-on Meldingsmotor (Webserver + Scheduler + HA WebSocket + Bron-sync)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

from aiohttp import web

from .db import (
    DEFAULT_NOTION_TYPE_MODES,
    VALID_MODES,
    Database,
    from_iso,
    is_in_quiet_hours,
    next_quiet_end,
    now_tz,
    to_iso,
)
from .ha_client import HomeAssistantClient
from .parser import build_tts_text, parse_inline_tags
from .sources.ics_source import fetch_ics_reminders
from .sources.ms365 import MS365Client
from .sources.notion_source import NotionSource

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("meldingsmotor")

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"


def load_addon_options(data_dir: Path) -> dict[str, Any]:
    opt_file = data_dir / "options.json"
    if opt_file.exists():
        try:
            return json.loads(opt_file.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Kon options.json niet lezen: %s", exc)
    return {}


class MeldingsmotorEngine:
    def __init__(self, data_dir: Path, ha_url: str, ha_token: str, initial_options: Optional[dict[str, Any]] = None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.data_dir / "meldingsmotor.db")
        self.base_options = initial_options if initial_options is not None else load_addon_options(self.data_dir)

        cfg = self.effective_settings()
        self.ha = HomeAssistantClient(
            ha_url,
            ha_token,
            cfg["notify_service"],
            alarm_tts_text=cfg["alarm_tts_text"],
        )
        self.ms365 = MS365Client(
            self.data_dir / "ms365_token.json",
            client_id=cfg["ms365_client_id"],
            tenant_id=cfg["ms365_tenant_id"],
            tz_name=cfg["timezone"],
        )
        self.notion = NotionSource(
            token=cfg["notion_token"],
            taken_db_id=cfg["notion_taken_db_id"],
            prive_db_id=cfg["notion_prive_db_id"],
            kleine_acties_db_id=cfg["notion_kleine_acties_db_id"],
            tz_name=cfg["timezone"],
        )
        self.sync_status: dict[str, dict[str, Any]] = {
            "outlook": {"ok": None, "count": 0, "last_sync": None, "error": ""},
            "todo": {"ok": None, "count": 0, "last_sync": None, "error": ""},
            "offerte": {"ok": None, "count": 0, "last_sync": None, "error": ""},
            "notion": {"ok": None, "count": 0, "last_sync": None, "error": ""},
        }
        self._last_offerte_sync: float = 0.0
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    def effective_settings(self) -> dict[str, Any]:
        """Combineert HA Add-on options.json met via de UI gewijzigde instellingen."""
        defaults = {
            "notify_service": "notify.mobile_app_telefoon",
            "alarm_tts_text": "Let op, alarm! Er is een nieuwe melding.",
            "timezone": "Europe/Amsterdam",
            "quiet_hours_enabled": True,
            "quiet_start": "22:30",
            "quiet_end": "07:00",
            "sync_interval_sec": 120,
            "offerte_sync_interval_min": 60,
            "outlook_ics_url": "",
            "ms365_client_id": "",
            "ms365_tenant_id": "common",
            "ms365_todo_complete_on_ack": True,
            "notion_token": "",
            "notion_taken_db_id": "",
            "notion_kleine_acties_db_id": "",
            "notion_prive_db_id": "",
            "notion_complete_on_ack": False,
            "notion_type_modes": dict(DEFAULT_NOTION_TYPE_MODES),
        }
        merged = dict(defaults)
        for k, v in self.base_options.items():
            if k in merged and v not in (None, ""):
                merged[k] = v
        # UI-overschrijvingen uit SQLite winnen (tenzij leeg en options.json wel gevuld)
        for k, v in self.db.get_all_settings().items():
            if k in merged:
                merged[k] = v
        # Normaliseer notion_type_modes (vul ontbrekende standaard-types aan)
        ntm = dict(DEFAULT_NOTION_TYPE_MODES)
        raw_ntm = merged.get("notion_type_modes")
        if isinstance(raw_ntm, str):
            try:
                raw_ntm = json.loads(raw_ntm)
            except Exception:
                raw_ntm = {}
        if isinstance(raw_ntm, dict):
            for tk, tv in raw_ntm.items():
                if str(tv).lower() in ("stem", "alarm", "stil", "geen"):
                    ntm[str(tk)] = str(tv).lower()
        merged["notion_type_modes"] = ntm
        return merged

    def apply_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = set(self.effective_settings().keys())
        for k, v in patch.items():
            if k not in allowed:
                continue
            # Maskeerde lege wachtwoorden niet overschrijven
            if k == "notion_token" and v == "********":
                continue
            self.db.set_setting(k, v)
        cfg = self.effective_settings()
        self.ha.notify_service = cfg["notify_service"]
        self.ha.alarm_tts_text = cfg["alarm_tts_text"]
        self.ms365.configure(cfg["ms365_client_id"], cfg["ms365_tenant_id"])
        self.notion.configure(
            cfg["notion_token"],
            cfg["notion_taken_db_id"],
            cfg["notion_prive_db_id"],
            cfg["notion_kleine_acties_db_id"],
        )
        return cfg

    def public_settings(self) -> dict[str, Any]:
        cfg = self.effective_settings()
        out = dict(cfg)
        out["notion_token_set"] = bool(cfg.get("notion_token"))
        out["notion_token"] = "********" if cfg.get("notion_token") else ""
        return out

    # ------------------------------------------------------------------ Core actions
    async def fire_reminder_now(self, reminder_id: str) -> Optional[dict[str, Any]]:
        cfg = self.effective_settings()
        item = self.db.get_reminder(reminder_id)
        if not item:
            return None
        await self.ha.send_reminder(item)
        return self.db.record_fired(reminder_id, now_tz(cfg["timezone"]), cfg["timezone"])

    async def accept_reminder(self, reminder_id: str) -> dict[str, Any]:
        cfg = self.effective_settings()
        tz = cfg["timezone"]
        item, next_item = self.db.accept_reminder(reminder_id, tz)
        if not item:
            return {"ok": False, "error": "Melding niet gevonden"}
        await self.ha.clear_notification(reminder_id)

        meta = item.get("external_meta") or {}
        if item["source"] == "todo" and cfg.get("ms365_todo_complete_on_ack"):
            if meta.get("list_id") and meta.get("task_id"):
                done = await self.ms365.complete_todo_task(meta["list_id"], meta["task_id"])
                if done:
                    self.db.log_event(reminder_id, "todo_completed", "Afgerond in Microsoft To Do", tz)

        if item["source"] == "notion" and cfg.get("notion_complete_on_ack"):
            if meta.get("page_id"):
                done = await self.notion.complete_page(meta["page_id"], bool(meta.get("has_uitgevoerd")))
                if done:
                    self.db.log_event(reminder_id, "notion_completed", "Gereed gezet in Notion", tz)

        return {"ok": True, "item": item, "next_item": next_item}

    async def snooze_reminder(self, reminder_id: str, minutes: Optional[int] = None) -> dict[str, Any]:
        cfg = self.effective_settings()
        item = self.db.snooze_reminder(reminder_id, minutes, cfg["timezone"])
        if not item:
            return {"ok": False, "error": "Melding niet gevonden"}
        await self.ha.clear_notification(reminder_id)
        return {"ok": True, "item": item}

    async def handle_phone_action(self, action: str) -> None:
        log.info("Telefoonactie ontvangen: %s", action)
        if action.startswith("MM_ACK_"):
            rid = action[len("MM_ACK_"):]
            await self.accept_reminder(rid)
        elif action.startswith("MM_SNOOZE_"):
            rest = action[len("MM_SNOOZE_"):]
            parts = rest.rsplit("_", 1)
            rid = parts[0]
            mins = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else None
            await self.snooze_reminder(rid, mins)

    async def handle_ha_new_event(self, data: dict[str, Any]) -> None:
        """Ontvangt HA-event `meldingsmotor_nieuw` (bv. vanuit wasmachine/droger-automatisering)."""
        cfg = self.effective_settings()
        tz = cfg["timezone"]
        raw_title = str(data.get("title") or "").strip()
        if not raw_title:
            return
        cat = str(data.get("category") or "apparaat")
        cat_def = self.db.get_category(cat)
        tags = parse_inline_tags(raw_title)
        if tags.skip:
            return
        now_s = to_iso(now_tz(tz))
        mode = data.get("mode") or tags.mode or cat_def["mode"]
        item = self.db.create_reminder(
            {
                "source": "apparaat" if cat == "apparaat" else "handmatig",
                "category": cat,
                "title": tags.clean_text,
                "message": str(data.get("message") or ""),
                "tts_text": str(data.get("tts_text") or build_tts_text(tags.clean_text, cat)),
                "mode": mode,
                "due_at": data.get("due_at") or now_s,
                "interval_min": data.get("interval_min") or tags.interval_min or cat_def["interval_min"],
                "max_repeats": data.get("max_repeats") or tags.max_repeats or cat_def["max_repeats"],
                "snooze_min": data.get("snooze_min") or tags.snooze_min or cat_def["snooze_min"],
                "ignore_quiet": data.get("ignore_quiet", tags.ignore_quiet if tags.ignore_quiet is not None else cat_def["ignore_quiet"]),
            },
            tz,
        )
        log.info("HA-event melding aangemaakt: %s (%s)", item["title"], item["mode"])

    # ------------------------------------------------------------------ Scheduler & Sync
    async def scheduler_tick(self) -> int:
        cfg = self.effective_settings()
        tz = cfg["timezone"]
        now_dt = now_tz(tz)
        due = self.db.get_due_reminders(now_dt, tz)
        fired = 0
        for item in due:
            if (
                cfg.get("quiet_hours_enabled")
                and not item.get("ignore_quiet")
                and is_in_quiet_hours(now_dt, cfg["quiet_start"], cfg["quiet_end"])
            ):
                resume = next_quiet_end(now_dt, cfg["quiet_end"])
                self.db.defer_for_quiet_hours(item["id"], resume, tz)
                continue
            ok = await self.ha.send_reminder(item)
            if ok:
                self.db.record_fired(item["id"], now_dt, tz)
                fired += 1
            else:
                # Korte herpoging over 1 min bij tijdelijke netwerkfout
                self.db.update_reminder(
                    item["id"],
                    {"next_fire_at": to_iso(now_dt + timedelta(minutes=1))},
                    tz,
                )
        return fired

    async def sync_all_sources(self, force_offerte: bool = False) -> dict[str, Any]:
        cfg = self.effective_settings()
        tz = cfg["timezone"]
        ts_now = to_iso(now_tz(tz))
        cats = self.db.get_categories()

        # 1. Outlook-agenda (Graph API primair, ICS als fallback)
        if cats["outlook"]["enabled"]:
            try:
                cal_items: list[dict[str, Any]] = []
                used = False
                if self.ms365.status()["connected"]:
                    cal_items = await self.ms365.fetch_calendar_reminders(cats["outlook"])
                    used = True
                elif cfg.get("outlook_ics_url"):
                    cal_items = await fetch_ics_reminders(cfg["outlook_ics_url"], cats["outlook"], tz_name=tz)
                    used = True
                if used:
                    for it in cal_items:
                        self.db.upsert_external_reminder(it, tz)
                    self.sync_status["outlook"] = {"ok": True, "count": len(cal_items), "last_sync": ts_now, "error": ""}
                else:
                    self.sync_status["outlook"] = {"ok": None, "count": 0, "last_sync": ts_now, "error": "Niet gekoppeld"}
            except Exception as exc:
                log.error("Outlook sync fout: %s", exc)
                self.sync_status["outlook"] = {"ok": False, "count": 0, "last_sync": ts_now, "error": str(exc)}

        # 2. Microsoft To Do
        if cats["todo"]["enabled"]:
            try:
                if self.ms365.status()["connected"]:
                    todo_items = await self.ms365.fetch_todo_reminders(cats["todo"])
                    active_ids = set()
                    for it in todo_items:
                        active_ids.add(it["external_id"])
                        self.db.upsert_external_reminder(it, tz)
                    self.db.mark_external_completed_gone("todo", active_ids, tz)
                    self.sync_status["todo"] = {"ok": True, "count": len(todo_items), "last_sync": ts_now, "error": ""}
                else:
                    self.sync_status["todo"] = {"ok": None, "count": 0, "last_sync": ts_now, "error": "Niet gekoppeld"}
            except Exception as exc:
                log.error("To Do sync fout: %s", exc)
                self.sync_status["todo"] = {"ok": False, "count": 0, "last_sync": ts_now, "error": str(exc)}

        # 3. Outlook Concepten (Offerte-concepten, eigen rustiger controle-interval bijv. 60 min)
        offerte_cat = cats.get("offerte")
        if offerte_cat and offerte_cat["enabled"]:
            offerte_interval_sec = max(120, int(cfg.get("offerte_sync_interval_min") or 60) * 60)
            now_mono = time.monotonic()
            if self.ms365.status()["connected"]:
                if force_offerte or self._last_offerte_sync == 0.0 or (now_mono - self._last_offerte_sync) >= offerte_interval_sec:
                    try:
                        draft_items = await self.ms365.fetch_offerte_draft_reminders(offerte_cat)
                        active_ids = set()
                        for it in draft_items:
                            active_ids.add(it["external_id"])
                            self.db.upsert_external_reminder(it, tz)
                        self.db.mark_external_completed_gone("offerte", active_ids, tz)
                        self._last_offerte_sync = now_mono
                        self.sync_status["offerte"] = {"ok": True, "count": len(draft_items), "last_sync": ts_now, "error": ""}
                    except PermissionError as exc:
                        log.warning("Offerte-concepten sync: %s", exc)
                        self._last_offerte_sync = now_mono
                        self.sync_status["offerte"] = {"ok": False, "count": 0, "last_sync": ts_now, "error": str(exc)}
                    except Exception as exc:
                        log.error("Offerte-concepten sync fout: %s", exc)
                        self.sync_status["offerte"] = {"ok": False, "count": 0, "last_sync": ts_now, "error": str(exc)}
            else:
                self.sync_status["offerte"] = {"ok": None, "count": 0, "last_sync": ts_now, "error": "Niet gekoppeld"}

        # 4. Notion Taken + Kleine acties + Privé Taken
        if cats["notion"]["enabled"]:
            try:
                if cfg.get("notion_token"):
                    notion_items = await self.notion.fetch_reminders(
                        cats["notion"],
                        type_modes=cfg.get("notion_type_modes"),
                    )
                    active_ids = set()
                    for it in notion_items:
                        active_ids.add(it["external_id"])
                        self.db.upsert_external_reminder(it, tz)
                    self.db.mark_external_completed_gone("notion", active_ids, tz)
                    self.sync_status["notion"] = {"ok": True, "count": len(notion_items), "last_sync": ts_now, "error": ""}
                else:
                    self.sync_status["notion"] = {"ok": None, "count": 0, "last_sync": ts_now, "error": "Geen token"}
            except Exception as exc:
                log.error("Notion sync fout: %s", exc)
                self.sync_status["notion"] = {"ok": False, "count": 0, "last_sync": ts_now, "error": str(exc)}

        self.db.prune_old(14, tz)
        return self.sync_status

    async def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.scheduler_tick()
            except Exception as exc:
                log.error("Scheduler fout: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass

    async def _sync_loop(self) -> None:
        # Eerste sync kort na start
        await asyncio.sleep(3)
        while not self._stop_event.is_set():
            try:
                await self.sync_all_sources()
            except Exception as exc:
                log.error("Sync-loop fout: %s", exc)
            interval = max(30, int(self.effective_settings().get("sync_interval_sec", 120)))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def start_background(self, _app: web.Application) -> None:
        self._tasks = [
            asyncio.create_task(self._scheduler_loop(), name="scheduler"),
            asyncio.create_task(self._sync_loop(), name="source_sync"),
            asyncio.create_task(
                self.ha.listen_events(self.handle_phone_action, self.handle_ha_new_event, self._stop_event),
                name="ha_websocket",
            ),
        ]

    async def stop_background(self, _app: web.Application) -> None:
        self._stop_event.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.ha.close()
        self.db.close()


ENGINE_KEY = web.AppKey("engine", MeldingsmotorEngine)


def create_web_app(engine: MeldingsmotorEngine) -> web.Application:
    app = web.Application()
    app[ENGINE_KEY] = engine

    async def handle_index(_req: web.Request) -> web.Response:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def handle_state(_req: web.Request) -> web.Response:
        cfg = engine.effective_settings()
        return web.json_response(
            {
                "now": to_iso(now_tz(cfg["timezone"])),
                "reminders": engine.db.list_reminders(include_done=True, limit=250),
                "categories": engine.db.get_categories(),
                "settings": engine.public_settings(),
                "sync_status": engine.sync_status,
                "ms365": engine.ms365.status(),
                "logs": engine.db.get_recent_logs(40),
            }
        )

    async def handle_create_reminder(req: web.Request) -> web.Response:
        body = await req.json()
        raw_title = str(body.get("title") or "").strip()
        if not raw_title:
            return web.json_response({"error": "Titel is verplicht"}, status=400)
        cfg = engine.effective_settings()
        tz = cfg["timezone"]
        cat = str(body.get("category") or "handmatig")
        cat_def = engine.db.get_category(cat)
        tags = parse_inline_tags(raw_title)

        due_raw = body.get("due_at")
        if due_raw:
            dt = from_iso(due_raw, tz)
            due_iso = to_iso(dt) if dt else to_iso(now_tz(tz))
        else:
            due_iso = to_iso(now_tz(tz))

        mode = body.get("mode") or tags.mode or cat_def["mode"]
        item = engine.db.create_reminder(
            {
                "source": "handmatig",
                "category": cat,
                "title": tags.clean_text,
                "message": str(body.get("message") or ""),
                "tts_text": str(body.get("tts_text") or ""),
                "mode": mode,
                "due_at": due_iso,
                "event_at": due_iso,
                "interval_min": body.get("interval_min") or tags.interval_min or cat_def["interval_min"],
                "max_repeats": body.get("max_repeats") or tags.max_repeats or cat_def["max_repeats"],
                "snooze_min": body.get("snooze_min") or tags.snooze_min or cat_def["snooze_min"],
                "recurrence": body.get("recurrence") or "eenmalig",
                "ignore_quiet": body.get("ignore_quiet", tags.ignore_quiet if tags.ignore_quiet is not None else cat_def["ignore_quiet"]),
            },
            tz,
        )
        # Als de tijd nu of in het verleden ligt, meteen afvuren
        dt_due = from_iso(item["due_at"], tz)
        if dt_due and dt_due <= now_tz(tz) + timedelta(seconds=5):
            asyncio.create_task(engine.scheduler_tick())
        return web.json_response({"ok": True, "item": item}, status=201)

    async def handle_patch_reminder(req: web.Request) -> web.Response:
        rid = req.match_info["id"]
        body = await req.json()
        cfg = engine.effective_settings()
        if "due_at" in body and body["due_at"]:
            dt = from_iso(body["due_at"], cfg["timezone"])
            if dt:
                body["due_at"] = to_iso(dt)
                body["next_fire_at"] = to_iso(dt)
        updated = engine.db.update_reminder(rid, body, cfg["timezone"])
        if not updated:
            return web.json_response({"error": "Niet gevonden"}, status=404)
        return web.json_response({"ok": True, "item": updated})

    async def handle_delete_reminder(req: web.Request) -> web.Response:
        rid = req.match_info["id"]
        ok = engine.db.delete_reminder(rid)
        await engine.ha.clear_notification(rid)
        return web.json_response({"ok": ok})

    async def handle_accept(req: web.Request) -> web.Response:
        rid = req.match_info["id"]
        res = await engine.accept_reminder(rid)
        return web.json_response(res, status=200 if res.get("ok") else 404)

    async def handle_snooze(req: web.Request) -> web.Response:
        rid = req.match_info["id"]
        try:
            body = await req.json()
        except Exception:
            body = {}
        res = await engine.snooze_reminder(rid, body.get("minutes"))
        return web.json_response(res, status=200 if res.get("ok") else 404)

    async def handle_fire(req: web.Request) -> web.Response:
        rid = req.match_info["id"]
        item = await engine.fire_reminder_now(rid)
        if not item:
            return web.json_response({"error": "Niet gevonden"}, status=404)
        return web.json_response({"ok": True, "item": item})

    async def handle_test(req: web.Request) -> web.Response:
        body = await req.json()
        mode = body.get("mode", "alarm")
        if mode not in VALID_MODES:
            mode = "alarm"
        cfg = engine.effective_settings()
        now_s = to_iso(now_tz(cfg["timezone"]))
        title_map = {"stem": "Testmelding Stem", "alarm": "Testmelding Alarm", "stil": "Testmelding Stil"}
        item = engine.db.create_reminder(
            {
                "source": "handmatig",
                "category": "handmatig",
                "title": title_map.get(mode, "Testmelding"),
                "message": "Tik op Accepteren op je telefoon om de herhaling te stoppen.",
                "tts_text": "Dit is een testmelding van de centrale meldingsmotor." if mode == "stem" else "",
                "mode": mode,
                "due_at": now_s,
                "interval_min": 2,
                "max_repeats": 3,
                "snooze_min": 5,
                "ignore_quiet": True,
            },
            cfg["timezone"],
        )
        fired = await engine.fire_reminder_now(item["id"])
        return web.json_response({"ok": True, "item": fired})

    async def handle_update_category(req: web.Request) -> web.Response:
        cat = req.match_info["category"]
        body = await req.json()
        updated = engine.db.update_category(cat, body)
        return web.json_response({"ok": True, "category": updated})

    async def handle_update_settings(req: web.Request) -> web.Response:
        body = await req.json()
        engine.apply_settings(body)
        if "notion_type_modes" in body:
            asyncio.create_task(engine.sync_all_sources())
        return web.json_response({"ok": True, "settings": engine.public_settings()})

    async def handle_sync(_req: web.Request) -> web.Response:
        status = await engine.sync_all_sources(force_offerte=True)
        return web.json_response({"ok": True, "sync_status": status})

    async def handle_ms365_start(_req: web.Request) -> web.Response:
        try:
            info = await engine.ms365.start_device_flow()
            return web.json_response({"ok": True, **info})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ms365_poll(_req: web.Request) -> web.Response:
        res = await engine.ms365.poll_device_flow()
        if res.get("status") == "connected":
            asyncio.create_task(engine.sync_all_sources())
        return web.json_response(res)

    async def handle_ms365_pkce_start(_req: web.Request) -> web.Response:
        try:
            info = engine.ms365.start_pkce_flow()
            return web.json_response({"ok": True, **info})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ms365_pkce_exchange(req: web.Request) -> web.Response:
        try:
            body = await req.json()
            res = await engine.ms365.exchange_pkce_code(str(body.get("code_or_url") or ""))
            asyncio.create_task(engine.sync_all_sources(force_offerte=True))
            return web.json_response({"ok": True, **res})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ms365_disconnect(_req: web.Request) -> web.Response:
        engine.ms365.disconnect()
        return web.json_response({"ok": True})

    app.router.add_get("/", handle_index)
    app.router.add_get("/api/state", handle_state)
    app.router.add_post("/api/reminders", handle_create_reminder)
    app.router.add_patch("/api/reminders/{id}", handle_patch_reminder)
    app.router.add_delete("/api/reminders/{id}", handle_delete_reminder)
    app.router.add_post("/api/reminders/{id}/accept", handle_accept)
    app.router.add_post("/api/reminders/{id}/snooze", handle_snooze)
    app.router.add_post("/api/reminders/{id}/fire", handle_fire)
    app.router.add_post("/api/test", handle_test)
    app.router.add_put("/api/categories/{category}", handle_update_category)
    app.router.add_put("/api/settings", handle_update_settings)
    app.router.add_post("/api/sync", handle_sync)
    app.router.add_post("/api/ms365/device-start", handle_ms365_start)
    app.router.add_post("/api/ms365/device-poll", handle_ms365_poll)
    app.router.add_post("/api/ms365/pkce-start", handle_ms365_pkce_start)
    app.router.add_post("/api/ms365/pkce-exchange", handle_ms365_pkce_exchange)
    app.router.add_post("/api/ms365/disconnect", handle_ms365_disconnect)

    return app


def _read_supervisor_token() -> str:
    for env_key in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    for s6_path in (
        Path("/run/s6/container_environment/SUPERVISOR_TOKEN"),
        Path("/run/s6/container_environment/HASSIO_TOKEN"),
    ):
        try:
            if s6_path.exists():
                val = s6_path.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except Exception:
            pass
    return ""


def main() -> None:
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    sup_token = _read_supervisor_token()
    if sup_token:
        ha_url = os.environ.get("HA_URL", "http://supervisor/core")
        ha_token = sup_token
    else:
        ha_url = os.environ.get("HA_URL", "http://homeassistant.local:8123")
        ha_token = os.environ.get("HA_TOKEN", "")

    port = int(os.environ.get("PORT", "8099"))
    engine = MeldingsmotorEngine(data_dir=data_dir, ha_url=ha_url, ha_token=ha_token)
    app = create_web_app(engine)
    app.on_startup.append(engine.start_background)
    app.on_cleanup.append(engine.stop_background)

    log.info("Meldingsmotor gestart op poort %s (HA=%s)", port, ha_url)
    web.run_app(app, host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
