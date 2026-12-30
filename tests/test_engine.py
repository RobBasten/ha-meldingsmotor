"""Geautomatiseerde tests voor HA Meldingsmotor."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "meldingsmotor"))

from app.db import Database, compute_next_recurrence, is_in_quiet_hours, to_iso  # noqa: E402
from app.ha_client import HomeAssistantClient  # noqa: E402
from app.main import MeldingsmotorEngine, create_web_app  # noqa: E402
from app.parser import build_tts_text, parse_inline_tags  # noqa: E402
from app.sources.ics_source import parse_ics_events  # noqa: E402
from app.sources.ms365 import is_offerte_draft  # noqa: E402
from app.sources.notion_source import _normalize_type_modes, _resolve_mode_for_type  # noqa: E402


TZ = ZoneInfo("Europe/Amsterdam")


class TestParser(unittest.TestCase):
    def test_inline_tags(self):
        p = parse_inline_tags("Overleg Equans [stem] [5m] [voor:15m] [dringend]")
        self.assertEqual(p.clean_text, "Overleg Equans")
        self.assertEqual(p.mode, "stem")
        self.assertEqual(p.interval_min, 5)
        self.assertEqual(p.lead_min, 15)
        self.assertTrue(p.ignore_quiet)
        self.assertFalse(p.skip)

    def test_alarm_and_skip(self):
        p1 = parse_inline_tags("[alarm] [10min] Eieren rapen")
        self.assertEqual(p1.clean_text, "Eieren rapen")
        self.assertEqual(p1.mode, "alarm")
        self.assertEqual(p1.interval_min, 10)

        p2 = parse_inline_tags("Verjaardag Piet [stil]")
        self.assertTrue(p2.skip)

    def test_tts_strips_emojis_and_tags(self):
        txt = build_tts_text("🧺 Wasmachine klaar [stem]", "apparaat")
        self.assertEqual(txt, "Wasmachine klaar.")
        txt2 = build_tts_text("Overleg Equans [5m]", "outlook", event_time_hhmm="14:00", lead_min=10)
        self.assertEqual(txt2, "Afspraak om 14:00: Overleg Equans.")


class TestDatabaseAndQuietHours(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_quiet_hours_overnight(self):
        self.assertTrue(is_in_quiet_hours(datetime(2026, 12, 23, 23, 15, tzinfo=TZ), "22:30", "07:00"))
        self.assertTrue(is_in_quiet_hours(datetime(2026, 12, 23, 5, 0, tzinfo=TZ), "22:30", "07:00"))
        self.assertFalse(is_in_quiet_hours(datetime(2026, 12, 23, 7, 0, tzinfo=TZ), "22:30", "07:00"))
        self.assertFalse(is_in_quiet_hours(datetime(2026, 12, 23, 14, 0, tzinfo=TZ), "22:30", "07:00"))

    def test_recurrence_werkdagen(self):
        fri = datetime(2026, 12, 25, 8, 0, tzinfo=TZ)  # vrijdag
        nxt = compute_next_recurrence(fri, "werkdagen")
        self.assertEqual(nxt.weekday(), 0)  # maandag
        self.assertEqual(nxt.day, 28)

    def test_create_fire_snooze_accept_recurring(self):
        now = datetime(2026, 12, 23, 10, 0, tzinfo=TZ)
        item = self.db.create_reminder(
            {
                "title": "Eieren rapen",
                "mode": "alarm",
                "interval_min": 15,
                "max_repeats": 3,
                "due_at": to_iso(now),
                "recurrence": "dagelijks",
            }
        )
        self.assertEqual(item["status"], "pending")
        due = self.db.get_due_reminders(now + timedelta(seconds=1))
        self.assertEqual(len(due), 1)

        f1 = self.db.record_fired(item["id"], now)
        self.assertEqual(f1["status"], "alerting")
        self.assertEqual(f1["repeat_count"], 1)

        snz = self.db.snooze_reminder(item["id"], 20)
        self.assertEqual(snz["status"], "snoozed")

        acc, nxt = self.db.accept_reminder(item["id"])
        self.assertEqual(acc["status"], "accepted")
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["status"], "pending")
        self.assertEqual(nxt["title"], "Eieren rapen")

    def test_external_upsert_respects_accepted_and_reschedules(self):
        future_base = datetime.now(TZ) + timedelta(hours=2)
        t1 = to_iso(future_base)
        t2 = to_iso(future_base + timedelta(hours=2))
        base = {
            "source": "outlook",
            "category": "outlook",
            "external_id": "evt1",
            "title": "Overleg",
            "mode": "stem",
            "due_at": t1,
            "event_at": t1,
            "interval_min": 3,
            "max_repeats": 10,
            "snooze_min": 5,
            "ignore_quiet": False,
        }
        item, created = self.db.upsert_external_reminder(base)
        self.assertTrue(created)
        self.db.accept_reminder(item["id"])

        # Zelfde tijd blijft accepted
        same, created2 = self.db.upsert_external_reminder(base)
        self.assertFalse(created2)
        self.assertEqual(same["status"], "accepted")

        # Gewijzigde due_at bij ongewijzigde event_at (of verleden) mag accepted NOOIT heropenen
        past_shift = to_iso(datetime.now(TZ) - timedelta(minutes=2))
        still_acc, _ = self.db.upsert_external_reminder({**base, "due_at": past_shift, "event_at": t1})
        self.assertEqual(still_acc["status"], "accepted")

        # Nieuwe toekomstige event_at activeert wel opnieuw
        moved, _ = self.db.upsert_external_reminder({**base, "due_at": t2, "event_at": t2})
        self.assertEqual(moved["status"], "pending")
        self.assertEqual(moved["due_at"], t2)


class TestPayloadsAndICS(unittest.TestCase):
    def test_alarm_vs_stem_payloads(self):
        ha = HomeAssistantClient("http://supervisor/core", "tok", "notify.mobile_app_test")
        card_a, tts_a = ha.build_notification_payloads(
            {"id": "abc", "title": "Taak X", "category": "todo", "mode": "alarm", "interval_min": 15, "max_repeats": 12, "snooze_min": 15, "repeat_count": 0}
        )
        self.assertIsNotNone(tts_a)
        self.assertEqual(tts_a["message"], "TTS")
        self.assertEqual(tts_a["data"]["media_stream"], "alarm_stream")
        self.assertNotIn("Taak X", tts_a["data"]["tts_text"])
        self.assertEqual(card_a["data"]["channel"], "alarm_stream")
        self.assertEqual(card_a["data"]["actions"][0]["action"], "MM_ACK_abc")

        ha_silent_cue = HomeAssistantClient("http://supervisor/core", "tok", "notify.mobile_app_test", alarm_tts_text="")
        _, tts_none = ha_silent_cue.build_notification_payloads(
            {"id": "abc", "title": "Taak X", "category": "todo", "mode": "alarm", "interval_min": 15, "max_repeats": 12, "snooze_min": 15, "repeat_count": 0}
        )
        self.assertIsNone(tts_none)

        card_s, tts_s = ha.build_notification_payloads(
            {"id": "xyz", "title": "Overleg Equans", "category": "outlook", "mode": "stem", "interval_min": 3, "max_repeats": 10, "snooze_min": 5, "repeat_count": 1, "event_at": "2026-12-23T14:00:00+01:00"}
        )
        self.assertIsNotNone(tts_s)
        self.assertEqual(card_s["data"]["channel"], "meldingsmotor_stem")
        self.assertEqual(tts_s["message"], "TTS")
        self.assertEqual(tts_s["data"]["media_stream"], "alarm_stream")
        self.assertIn("14:00", tts_s["data"]["tts_text"])
        self.assertIn("Overleg Equans", tts_s["data"]["tts_text"])

        card_st, tts_st = ha.build_notification_payloads(
            {"id": "sil", "title": "Weekeinde W52", "category": "notion", "mode": "stil", "interval_min": 15, "max_repeats": 12, "snooze_min": 15, "repeat_count": 0}
        )
        self.assertIsNone(tts_st)
        self.assertEqual(card_st["data"]["channel"], "meldingsmotor_stil")
        self.assertEqual(card_st["data"]["importance"], "low")
        self.assertNotIn("vibrationPattern", card_st["data"])

    def test_notion_type_modes(self):
        modes = _normalize_type_modes(None)
        self.assertEqual(_resolve_mode_for_type("Dagstart", modes, "alarm"), "stem")
        self.assertEqual(_resolve_mode_for_type("Kleine acties", modes, "stem"), "alarm")
        self.assertEqual(_resolve_mode_for_type("Weekeinde", modes, "alarm"), "stil")
        self.assertEqual(_resolve_mode_for_type("Weekstart", modes, "alarm"), "stil")
        self.assertEqual(_resolve_mode_for_type("Maandeind", modes, "alarm"), "stil")
        self.assertEqual(_resolve_mode_for_type("", modes, "alarm"), "stil")
        custom = _normalize_type_modes({"Weekeinde": "geen"})
        self.assertEqual(_resolve_mode_for_type("Weekeinde", custom, "alarm"), "geen")

    def test_offerte_draft_detection_and_tts(self):
        self.assertTrue(is_offerte_draft("26012 Woonhuis Jansen - Offerte installatieadvies"))
        self.assertTrue(is_offerte_draft("26012 Woonhuis Jansen", "", ["Rechtsverhouding_DNR2011_juli2013_NED.pdf"]))
        self.assertTrue(is_offerte_draft("26012 Woonhuis Jansen", "Hierbij onze offerte inclusief DNR 2011.", []))
        self.assertFalse(is_offerte_draft("Lunch morgen", "Zullen we om 12 uur lunchen?", ["menu.pdf"]))
        self.assertEqual(
            build_tts_text("26012 Woonhuis Jansen", "offerte"),
            "Offerte-concept staat klaar om te beoordelen: 26012 Woonhuis Jansen.",
        )

    def test_ics_parser(self):
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:e1\r\n"
            "DTSTART;TZID=\"W. Europe Standard Time\":20261223T140000\r\n"
            "SUMMARY:Overleg Equans [alarm] [5m]\r\n"
            "LOCATION:Teams\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:e2\r\n"
            "STATUS:CANCELLED\r\n"
            "DTSTART:20261223T150000Z\r\n"
            "SUMMARY:Geannuleerd\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        cat_def = {"mode": "stem", "interval_min": 3, "lead_min": 10, "max_repeats": 10, "snooze_min": 5, "ignore_quiet": False}
        now = datetime(2026, 12, 23, 12, 0, tzinfo=TZ)
        items = parse_ics_events(ics, cat_def, now_dt=now)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Overleg Equans")
        self.assertEqual(items[0]["mode"], "alarm")
        self.assertEqual(items[0]["interval_min"], 5)
        self.assertTrue(items[0]["due_at"].startswith("2026-12-23T13:50:00"))


class TestAsyncEngineAndWebAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = MeldingsmotorEngine(
            data_dir=Path(self.tmp.name),
            ha_url="http://supervisor/core",
            ha_token="dummy",
            initial_options={"quiet_hours_enabled": False},
        )
        self.engine.ha.send_reminder = AsyncMock(return_value=True)
        self.engine.ha.clear_notification = AsyncMock(return_value=True)
        self.app = create_web_app(self.engine)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.engine.db.close()
        self.tmp.cleanup()

    async def test_full_api_and_phone_ack_flow(self):
        r_idx = await self.client.get("/")
        self.assertEqual(r_idx.status, 200)
        self.assertIn("Meldingsmotor", await r_idx.text())

        # Reminder aanmaken die direct afloopt
        past = to_iso(datetime.now(TZ) - timedelta(minutes=1))
        r_new = await self.client.post(
            "/api/reminders",
            json={"title": "Wasmachine leegmaken [stem] [5m]", "due_at": past},
        )
        self.assertEqual(r_new.status, 201)
        item = (await r_new.json())["item"]
        self.assertEqual(item["title"], "Wasmachine leegmaken")
        self.assertEqual(item["mode"], "stem")
        self.assertEqual(item["interval_min"], 5)

        # Wacht heel kort op automatische tick of draai expliciet
        await asyncio.sleep(0.05)
        if self.engine.ha.send_reminder.call_count == 0:
            await self.engine.scheduler_tick()
        self.assertGreaterEqual(self.engine.ha.send_reminder.call_count, 1)

        # Telefoon-actie SNOOZE simuleren
        await self.engine.handle_phone_action(f"MM_SNOOZE_{item['id']}_10")
        after_snz = self.engine.db.get_reminder(item["id"])
        self.assertEqual(after_snz["status"], "snoozed")

        # Telefoon-actie ACK simuleren
        await self.engine.handle_phone_action(f"MM_ACK_{item['id']}")
        after_ack = self.engine.db.get_reminder(item["id"])
        self.assertEqual(after_ack["status"], "accepted")
        self.engine.ha.clear_notification.assert_awaited_with(item["id"])

        # HA-event meldingsmotor_nieuw simuleren (wasmachine/droger)
        await self.engine.handle_ha_new_event(
            {"title": "Droger is klaar!", "category": "apparaat", "mode": "stem", "interval_min": 30}
        )
        st = await (await self.client.get("/api/state")).json()
        titles = [x["title"] for x in st["reminders"]]
        self.assertIn("Droger is klaar!", titles)


if __name__ == "__main__":
    unittest.main()
