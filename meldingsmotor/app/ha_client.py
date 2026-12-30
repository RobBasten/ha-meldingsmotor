"""Home Assistant REST + WebSocket client voor meldingen (Alarm / Stem TTS) en actieknoppen."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Optional

import aiohttp

from .parser import build_tts_text

log = logging.getLogger("meldingsmotor.ha")


CATEGORY_ICONS = {
    "outlook": "📅",
    "todo": "☑️",
    "offerte": "📄",
    "notion": "📝",
    "handmatig": "🔔",
    "apparaat": "🧺",
}


class HomeAssistantClient:
    """Praat met Home Assistant via Supervisor-proxy (in Add-on) of directe URL+token (lokaal testen)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        notify_service: str = "notify.mobile_app_telefoon",
        alarm_tts_text: str = "Let op, alarm! Er is een nieuwe melding.",
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.notify_service = notify_service.strip()
        self.alarm_tts_text = alarm_tts_text
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def ws_url(self) -> str:
        if self.base_url.startswith("https://"):
            return "wss://" + self.base_url[len("https://"):] + "/websocket"
        if self.base_url.startswith("http://"):
            return "ws://" + self.base_url[len("http://"):] + "/websocket"
        return self.base_url + "/websocket"

    @property
    def api_base(self) -> str:
        if self.base_url.endswith("/api"):
            return self.base_url
        return self.base_url + "/api"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _service_path(self) -> str:
        svc = self.notify_service
        if "." in svc:
            domain, service = svc.split(".", 1)
        else:
            domain, service = "notify", svc
        return f"{self.api_base}/services/{domain}/{service}"

    def build_notification_payloads(self, reminder: dict[str, Any]) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        """Bouwt de Android Companion App payload(s): visuele kaart + optionele TTS-call."""
        rid = reminder["id"]
        cat = reminder.get("category") or "handmatig"
        icon = CATEGORY_ICONS.get(cat, "🔔")
        mode = reminder.get("mode") or "stem"
        snooze_min = int(reminder.get("snooze_min") or 10)
        attempt = int(reminder.get("repeat_count") or 0) + 1
        max_rep = int(reminder.get("max_repeats") or 12)
        interval_min = int(reminder.get("interval_min") or 10)

        title = f"{icon} {reminder['title']}"
        msg_parts = []
        if reminder.get("message"):
            msg_parts.append(reminder["message"])
        msg_parts.append(f"Herhaling {attempt}/{max_rep} (elke {interval_min} min) · Tik op Accepteren.")
        message = " — ".join(msg_parts) if len(msg_parts) > 1 else msg_parts[0]

        actions = [
            {"action": f"MM_ACK_{rid}", "title": "✅ Accepteren"},
            {"action": f"MM_SNOOZE_{rid}_{snooze_min}", "title": f"💤 +{snooze_min} min"},
        ]

        if mode == "stil":
            # Stille melding: alleen visuele kaart zonder geluid, trillen of spraak.
            card_payload = {
                "title": f"🔇 {title}",
                "message": message,
                "data": {
                    "tag": f"mm_{rid}",
                    "ttl": 0,
                    "priority": "normal",
                    "channel": "meldingsmotor_stil",
                    "importance": "low",
                    "sticky": True,
                    "persistent": True,
                    "actions": actions,
                },
            }
            return card_payload, None

        if mode == "alarm":
            # Alarm-modus: alarmkaart + (optioneel) kort neutraal signaal via media_stream=alarm_stream
            # zonder de inhoud van de melding voor te lezen (breekt op Samsung door Stil/Trillen heen).
            card_payload = {
                "title": title,
                "message": message,
                "data": {
                    "tag": f"mm_{rid}",
                    "ttl": 0,
                    "priority": "high",
                    "channel": "alarm_stream",
                    "vibrationPattern": "500, 200, 500, 200, 500, 200, 1000",
                    "sticky": True,
                    "persistent": True,
                    "actions": actions,
                },
            }
            cue = (self.alarm_tts_text or "").strip()
            alarm_tts_payload = (
                {
                    "message": "TTS",
                    "data": {
                        "ttl": 0,
                        "priority": "high",
                        "media_stream": "alarm_stream",
                        "tts_text": cue,
                    },
                }
                if cue
                else None
            )
            return card_payload, alarm_tts_payload

        # Stem-modus: visuele kaart op eigen kanaal (meldingsmotor_stem) + volledige TTS over alarm_stream.
        event_hhmm = None
        if reminder.get("event_at") and len(str(reminder["event_at"])) >= 16:
            event_hhmm = str(reminder["event_at"])[11:16]

        tts_text = build_tts_text(
            title=reminder["title"],
            category=cat,
            event_time_hhmm=event_hhmm,
            custom_tts=reminder.get("tts_text"),
        )
        card_payload = {
            "title": f"🔊 {title}",
            "message": message,
            "data": {
                "tag": f"mm_{rid}",
                "ttl": 0,
                "priority": "high",
                "channel": "meldingsmotor_stem",
                "vibrationPattern": "250, 150, 250",
                "sticky": True,
                "persistent": True,
                "actions": actions,
            },
        }
        tts_payload = {
            "message": "TTS",
            "data": {
                "ttl": 0,
                "priority": "high",
                "media_stream": "alarm_stream",
                "tts_text": tts_text,
            },
        }
        return card_payload, tts_payload

    async def send_reminder(self, reminder: dict[str, Any]) -> bool:
        card_payload, tts_payload = self.build_notification_payloads(reminder)
        ok = await self._post_notify(card_payload)
        if tts_payload:
            # Korte pauze (1,2 s) zodat een eventueel kaart-pingetje klaar is vóór de stem spreekt.
            await asyncio.sleep(1.2)
            tts_ok = await self._post_notify(tts_payload)
            ok = ok and tts_ok
        return ok

    async def clear_notification(self, reminder_id: str) -> bool:
        return await self._post_notify(
            {
                "message": "clear_notification",
                "data": {"tag": f"mm_{reminder_id}"},
            }
        )

    async def _post_notify(self, payload: dict[str, Any]) -> bool:
        if not self.token:
            log.warning("Geen HA-token ingesteld; melding overgeslagen: %s", payload.get("title") or payload.get("message"))
            return False
        sess = await self._get_session()
        url = self._service_path()
        try:
            async with sess.post(url, headers=self._headers(), json=payload) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    log.error("HA notify fout (%s): %s", resp.status, body[:300])
                    return False
                return True
        except Exception as exc:
            log.error("HA notify netwerkfout: %s", exc)
            return False

    async def listen_events(
        self,
        on_action: Callable[[str], Awaitable[None]],
        on_new_event: Callable[[dict[str, Any]], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None:
        """Luistert 24/7 op de HA WebSocket naar actieknoppen van de telefoon én custom trigger-events."""
        if not self.token:
            log.warning("Geen HA-token; WebSocket-listener niet gestart.")
            return

        backoff = 2
        while not stop_event.is_set():
            try:
                sess = await self._get_session()
                ws_endpoint = self.ws_url
                # Supervisor proxy gebruikt /core/websocket, gewone HA /api/websocket
                if "/core" in self.base_url and ws_endpoint.endswith("/websocket") and not ws_endpoint.endswith("/core/websocket"):
                    ws_endpoint = self.base_url.replace("http://", "ws://").replace("https://", "wss://") + "/websocket"
                elif "/api" not in ws_endpoint and "/core/" not in ws_endpoint:
                    ws_endpoint = self.base_url.replace("http://", "ws://").replace("https://", "wss://") + "/api/websocket"

                log.info("Verbinden met HA WebSocket: %s", ws_endpoint)
                async with sess.ws_connect(ws_endpoint, heartbeat=30) as ws:
                    backoff = 2
                    first = await ws.receive_json()
                    if first.get("type") == "auth_required":
                        await ws.send_json({"type": "auth", "access_token": self.token})
                        auth_res = await ws.receive_json()
                        if auth_res.get("type") != "auth_ok":
                            log.error("HA WebSocket auth mislukt: %s", auth_res)
                            await asyncio.sleep(15)
                            continue

                    await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "mobile_app_notification_action"})
                    await ws.send_json({"id": 2, "type": "subscribe_events", "event_type": "meldingsmotor_nieuw"})
                    log.info("HA WebSocket geabonneerd op telefoonknoppen en meldingsmotor_nieuw.")

                    async for msg in ws:
                        if stop_event.is_set():
                            break
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            data = json.loads(msg.data)
                        except Exception:
                            continue
                        if data.get("type") != "event":
                            continue
                        ev = data.get("event") or {}
                        etype = ev.get("event_type")
                        edata = ev.get("data") or {}
                        if etype == "mobile_app_notification_action":
                            action = str(edata.get("action") or "")
                            if action.startswith("MM_"):
                                asyncio.create_task(on_action(action))
                        elif etype == "meldingsmotor_nieuw":
                            asyncio.create_task(on_new_event(edata))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("HA WebSocket onderbroken (%s); herverbinden over %ss", exc, backoff)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(60, backoff * 2)
