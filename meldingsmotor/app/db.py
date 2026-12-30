"""SQLite-opslag voor de centrale Meldingsmotor."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo


VALID_MODES = ("alarm", "stem", "stil")

DEFAULT_NOTION_TYPE_MODES: dict[str, str] = {
    "Dagstart": "stem",
    "Kleine acties": "alarm",
    "Weekstart": "stil",
    "Weekeinde": "stil",
    "Maandeind": "stil",
    "_overig": "stil",
}


DEFAULT_CATEGORIES: dict[str, dict[str, Any]] = {
    "outlook": {
        "label": "Outlook-agenda",
        "mode": "stem",
        "interval_min": 3,
        "lead_min": 10,
        "max_repeats": 10,
        "snooze_min": 5,
        "ignore_quiet": False,
        "enabled": True,
    },
    "todo": {
        "label": "Microsoft To Do",
        "mode": "alarm",
        "interval_min": 15,
        "lead_min": 0,
        "max_repeats": 12,
        "snooze_min": 15,
        "ignore_quiet": False,
        "enabled": True,
    },
    "offerte": {
        "label": "Offerte-concepten",
        "mode": "stem",
        "interval_min": 60,
        "lead_min": 0,
        "max_repeats": 12,
        "snooze_min": 60,
        "ignore_quiet": False,
        "enabled": True,
    },
    "notion": {
        "label": "Notion Taken",
        "mode": "alarm",
        "interval_min": 15,
        "lead_min": 0,
        "max_repeats": 12,
        "snooze_min": 15,
        "ignore_quiet": False,
        "enabled": True,
    },
    "handmatig": {
        "label": "Losse reminder",
        "mode": "stem",
        "interval_min": 10,
        "lead_min": 0,
        "max_repeats": 12,
        "snooze_min": 10,
        "ignore_quiet": False,
        "enabled": True,
    },
    "apparaat": {
        "label": "Wasmachine / Apparaat",
        "mode": "stem",
        "interval_min": 30,
        "lead_min": 0,
        "max_repeats": 12,
        "snooze_min": 15,
        "ignore_quiet": True,
        "enabled": True,
    },
}


def now_tz(tz_name: str = "Europe/Amsterdam") -> datetime:
    return datetime.now(ZoneInfo(tz_name))


def to_iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def from_iso(val: Optional[str], tz_name: str = "Europe/Amsterdam") -> Optional[datetime]:
    if not val:
        return None
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    tz = ZoneInfo(tz_name)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def is_in_quiet_hours(dt: datetime, quiet_start: str, quiet_end: str) -> bool:
    """Controleert of dt binnen [quiet_start, quiet_end) valt (ondersteunt nachtovergang)."""
    try:
        sh, sm = [int(x) for x in quiet_start.split(":")[:2]]
        eh, em = [int(x) for x in quiet_end.split(":")[:2]]
    except Exception:
        return False
    cur = dt.hour * 60 + dt.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur < end_m
    return cur >= start_m or cur < end_m


def next_quiet_end(dt: datetime, quiet_end: str) -> datetime:
    eh, em = [int(x) for x in quiet_end.split(":")[:2]]
    cand = dt.replace(hour=eh, minute=em, second=0, microsecond=0)
    if cand <= dt:
        cand += timedelta(days=1)
    return cand


def compute_next_recurrence(dt: datetime, recurrence: str) -> Optional[datetime]:
    rec = (recurrence or "eenmalig").lower()
    if rec == "dagelijks":
        return dt + timedelta(days=1)
    if rec == "werkdagen":
        nxt = dt + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt
    if rec == "wekelijks":
        return dt + timedelta(days=7)
    return None


class Database:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,           -- handmatig | outlook | todo | notion | apparaat
                    external_id TEXT,               -- uniek ID bij externe bron
                    external_meta TEXT DEFAULT '{}',-- JSON met extra bron-ID's (bv. todo list_id)
                    title TEXT NOT NULL,
                    message TEXT DEFAULT '',
                    tts_text TEXT DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'handmatig',
                    mode TEXT NOT NULL DEFAULT 'stem', -- alarm | stem
                    due_at TEXT NOT NULL,           -- ISO-tijdstip waarop de eerste melding start
                    event_at TEXT,                  -- ISO-tijdstip van de afspraak zelf (indien vooraf gemeld)
                    next_fire_at TEXT NOT NULL,     -- ISO-tijdstip volgende herhaling
                    interval_min INTEGER NOT NULL DEFAULT 10,
                    max_repeats INTEGER NOT NULL DEFAULT 12,
                    snooze_min INTEGER NOT NULL DEFAULT 10,
                    repeat_count INTEGER NOT NULL DEFAULT 0,
                    recurrence TEXT NOT NULL DEFAULT 'eenmalig', -- eenmalig | dagelijks | werkdagen | wekelijks
                    ignore_quiet INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending', -- pending | alerting | snoozed | accepted | expired
                    last_fired_at TEXT,
                    accepted_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_reminders_source_ext
                    ON reminders(source, external_id)
                    WHERE external_id IS NOT NULL AND external_id != '';

                CREATE INDEX IF NOT EXISTS idx_reminders_status_next
                    ON reminders(status, next_fire_at);

                CREATE TABLE IF NOT EXISTS category_defaults (
                    category TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    interval_min INTEGER NOT NULL,
                    lead_min INTEGER NOT NULL,
                    max_repeats INTEGER NOT NULL,
                    snooze_min INTEGER NOT NULL,
                    ignore_quiet INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS event_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    reminder_id TEXT,
                    action TEXT NOT NULL,
                    detail TEXT DEFAULT ''
                );
                """
            )
            for cat, cfg in DEFAULT_CATEGORIES.items():
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO category_defaults
                        (category, label, mode, interval_min, lead_min, max_repeats, snooze_min, ignore_quiet, enabled)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cat,
                        cfg["label"],
                        cfg["mode"],
                        cfg["interval_min"],
                        cfg["lead_min"],
                        cfg["max_repeats"],
                        cfg["snooze_min"],
                        1 if cfg["ignore_quiet"] else 0,
                        1 if cfg["enabled"] else 0,
                    ),
                )
            self._conn.commit()

    # ------------------------------------------------------------------ Settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except Exception:
                return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self._conn.commit()

    def get_all_settings(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
            out: dict[str, Any] = {}
            for r in rows:
                try:
                    out[r["key"]] = json.loads(r["value"])
                except Exception:
                    out[r["key"]] = r["value"]
            return out

    # ------------------------------------------------------------------ Category defaults
    def get_categories(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM category_defaults ORDER BY category").fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                d = dict(r)
                d["ignore_quiet"] = bool(d["ignore_quiet"])
                d["enabled"] = bool(d["enabled"])
                out[d["category"]] = d
            return out

    def get_category(self, category: str) -> dict[str, Any]:
        cats = self.get_categories()
        return cats.get(category) or cats["handmatig"]

    def update_category(self, category: str, patch: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_category(category)
        mode = patch.get("mode", cur["mode"])
        if mode not in VALID_MODES:
            mode = cur["mode"]
        interval_min = max(1, min(240, int(patch.get("interval_min", cur["interval_min"]))))
        lead_min = max(0, min(1440, int(patch.get("lead_min", cur["lead_min"]))))
        max_repeats = max(1, min(200, int(patch.get("max_repeats", cur["max_repeats"]))))
        snooze_min = max(1, min(240, int(patch.get("snooze_min", cur["snooze_min"]))))
        ignore_quiet = 1 if patch.get("ignore_quiet", cur["ignore_quiet"]) else 0
        enabled = 1 if patch.get("enabled", cur["enabled"]) else 0
        label = str(patch.get("label", cur["label"])).strip() or cur["label"]

        with self._lock:
            self._conn.execute(
                """
                UPDATE category_defaults
                SET label=?, mode=?, interval_min=?, lead_min=?, max_repeats=?,
                    snooze_min=?, ignore_quiet=?, enabled=?
                WHERE category=?
                """,
                (label, mode, interval_min, lead_min, max_repeats, snooze_min, ignore_quiet, enabled, category),
            )
            self._conn.commit()
        return self.get_category(category)

    # ------------------------------------------------------------------ Reminders CRUD
    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["ignore_quiet"] = bool(d["ignore_quiet"])
        try:
            d["external_meta"] = json.loads(d.get("external_meta") or "{}")
        except Exception:
            d["external_meta"] = {}
        return d

    def list_reminders(self, include_done: bool = True, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            if include_done:
                rows = self._conn.execute(
                    """
                    SELECT * FROM reminders
                    ORDER BY
                        CASE status
                            WHEN 'alerting' THEN 0
                            WHEN 'snoozed' THEN 1
                            WHEN 'pending' THEN 2
                            ELSE 3
                        END,
                        next_fire_at ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM reminders
                    WHERE status IN ('pending', 'alerting', 'snoozed')
                    ORDER BY
                        CASE status
                            WHEN 'alerting' THEN 0
                            WHEN 'snoozed' THEN 1
                            ELSE 2
                        END,
                        next_fire_at ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_reminder(self, reminder_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def get_by_external(self, source: str, external_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reminders WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
            return self._row_to_dict(row) if row else None

    def create_reminder(self, data: dict[str, Any], tz_name: str = "Europe/Amsterdam") -> dict[str, Any]:
        rid = data.get("id") or uuid.uuid4().hex[:10]
        now_s = to_iso(now_tz(tz_name))
        cat_name = data.get("category") or data.get("source") or "handmatig"
        cat_def = self.get_category(cat_name)

        due_at = data.get("due_at") or now_s
        next_fire_at = data.get("next_fire_at") or due_at
        mode = data.get("mode") or cat_def["mode"]
        if mode not in VALID_MODES:
            mode = "stem"

        interval_min = max(1, min(240, int(data.get("interval_min") or cat_def["interval_min"])))
        max_repeats = max(1, min(200, int(data.get("max_repeats") or cat_def["max_repeats"])))
        snooze_min = max(1, min(240, int(data.get("snooze_min") or cat_def["snooze_min"])))
        ignore_quiet = 1 if data.get("ignore_quiet", cat_def["ignore_quiet"]) else 0
        recurrence = (data.get("recurrence") or "eenmalig").lower()
        if recurrence not in ("eenmalig", "dagelijks", "werkdagen", "wekelijks"):
            recurrence = "eenmalig"

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO reminders (
                    id, source, external_id, external_meta, title, message, tts_text,
                    category, mode, due_at, event_at, next_fire_at, interval_min,
                    max_repeats, snooze_min, repeat_count, recurrence, ignore_quiet,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'pending', ?, ?)
                """,
                (
                    rid,
                    data.get("source") or "handmatig",
                    data.get("external_id"),
                    json.dumps(data.get("external_meta") or {}, ensure_ascii=False),
                    str(data.get("title") or "").strip(),
                    str(data.get("message") or "").strip(),
                    str(data.get("tts_text") or "").strip(),
                    cat_name,
                    mode,
                    due_at,
                    data.get("event_at"),
                    next_fire_at,
                    interval_min,
                    max_repeats,
                    snooze_min,
                    recurrence,
                    ignore_quiet,
                    now_s,
                    now_s,
                ),
            )
            self._conn.commit()
        self.log_event(rid, "created", f"{data.get('source', 'handmatig')}: {data.get('title', '')}", tz_name)
        return self.get_reminder(rid)  # type: ignore

    def upsert_external_reminder(self, data: dict[str, Any], tz_name: str = "Europe/Amsterdam") -> tuple[dict[str, Any], bool]:
        """Voegt een externe melding toe of werkt titel/tijd bij zolang deze nog pending is."""
        source = data["source"]
        ext_id = data["external_id"]
        existing = self.get_by_external(source, ext_id)
        if not existing:
            return self.create_reminder(data, tz_name), True

        # Als de gebruiker de melding al heeft geaccepteerd of gesnoozed, respecteer dat
        # tenzij de externe afspraak aantoonbaar naar een nieuw toekomstig tijdstip is verzet.
        now_dt = now_tz(tz_name)
        now_s = to_iso(now_dt)
        if existing["status"] in ("accepted", "expired"):
            old_anchor = existing.get("event_at") or existing.get("due_at")
            new_anchor = data.get("event_at") or data.get("due_at")
            new_due_dt = from_iso(data.get("due_at"), tz_name)
            if new_anchor and new_anchor != old_anchor and new_due_dt and new_due_dt > now_dt:
                # Afspraak is aantoonbaar verplaatst naar de toekomst → opnieuw activeren!
                with self._lock:
                    self._conn.execute(
                        """
                        UPDATE reminders
                        SET title=?, message=?, tts_text=?, mode=?, due_at=?, event_at=?,
                            next_fire_at=?, interval_min=?, max_repeats=?, snooze_min=?,
                            ignore_quiet=?, repeat_count=0, status='pending', accepted_at=NULL,
                            external_meta=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            data["title"],
                            data.get("message", ""),
                            data.get("tts_text", ""),
                            data["mode"],
                            data["due_at"],
                            data.get("event_at"),
                            data["due_at"],
                            int(data["interval_min"]),
                            int(data["max_repeats"]),
                            int(data["snooze_min"]),
                            1 if data.get("ignore_quiet") else 0,
                            json.dumps(data.get("external_meta") or {}, ensure_ascii=False),
                            now_s,
                            existing["id"],
                        ),
                    )
                    self._conn.commit()
                self.log_event(existing["id"], "rescheduled", f"Nieuwe tijd: {data['due_at']}", tz_name)
                return self.get_reminder(existing["id"]), False  # type: ignore
            return existing, False

        if existing["status"] == "pending":
            with self._lock:
                self._conn.execute(
                    """
                    UPDATE reminders
                    SET title=?, message=?, tts_text=?, mode=?, due_at=?, event_at=?,
                        next_fire_at=?, interval_min=?, max_repeats=?, snooze_min=?,
                        ignore_quiet=?, external_meta=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        data["title"],
                        data.get("message", ""),
                        data.get("tts_text", ""),
                        data["mode"],
                        data["due_at"],
                        data.get("event_at"),
                        data["due_at"],
                        int(data["interval_min"]),
                        int(data["max_repeats"]),
                        int(data["snooze_min"]),
                        1 if data.get("ignore_quiet") else 0,
                        json.dumps(data.get("external_meta") or {}, ensure_ascii=False),
                        now_s,
                        existing["id"],
                    ),
                )
                self._conn.commit()
            return self.get_reminder(existing["id"]), False  # type: ignore

        return existing, False

    def update_reminder(self, reminder_id: str, patch: dict[str, Any], tz_name: str = "Europe/Amsterdam") -> Optional[dict[str, Any]]:
        cur = self.get_reminder(reminder_id)
        if not cur:
            return None
        now_s = to_iso(now_tz(tz_name))
        title = str(patch.get("title", cur["title"])).strip() or cur["title"]
        message = str(patch.get("message", cur["message"])).strip()
        tts_text = str(patch.get("tts_text", cur["tts_text"])).strip()
        mode = patch.get("mode", cur["mode"])
        if mode not in VALID_MODES:
            mode = cur["mode"]
        due_at = patch.get("due_at", cur["due_at"])
        next_fire_at = patch.get("next_fire_at", due_at if "due_at" in patch else cur["next_fire_at"])
        interval_min = max(1, min(240, int(patch.get("interval_min", cur["interval_min"]))))
        max_repeats = max(1, min(200, int(patch.get("max_repeats", cur["max_repeats"]))))
        snooze_min = max(1, min(240, int(patch.get("snooze_min", cur["snooze_min"]))))
        recurrence = patch.get("recurrence", cur["recurrence"])
        ignore_quiet = 1 if patch.get("ignore_quiet", cur["ignore_quiet"]) else 0
        status = patch.get("status", cur["status"])

        with self._lock:
            self._conn.execute(
                """
                UPDATE reminders
                SET title=?, message=?, tts_text=?, mode=?, due_at=?, next_fire_at=?,
                    interval_min=?, max_repeats=?, snooze_min=?, recurrence=?,
                    ignore_quiet=?, status=?, updated_at=?
                WHERE id=?
                """,
                (
                    title, message, tts_text, mode, due_at, next_fire_at,
                    interval_min, max_repeats, snooze_min, recurrence,
                    ignore_quiet, status, now_s, reminder_id,
                ),
            )
            self._conn.commit()
        return self.get_reminder(reminder_id)

    def delete_reminder(self, reminder_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def get_due_reminders(self, now_dt: datetime, tz_name: str = "Europe/Amsterdam") -> list[dict[str, Any]]:
        """Geeft alle actieve meldingen terug waarvan next_fire_at <= now_dt."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE status IN ('pending', 'alerting', 'snoozed')"
            ).fetchall()
        due = []
        for r in rows:
            item = self._row_to_dict(r)
            nf = from_iso(item["next_fire_at"], tz_name)
            if nf and nf <= now_dt:
                due.append(item)
        return due

    def record_fired(self, reminder_id: str, now_dt: datetime, tz_name: str = "Europe/Amsterdam") -> Optional[dict[str, Any]]:
        cur = self.get_reminder(reminder_id)
        if not cur:
            return None
        new_count = int(cur["repeat_count"]) + 1
        now_s = to_iso(now_dt)
        if new_count >= int(cur["max_repeats"]):
            new_status = "expired"
            next_fire = now_s
        else:
            new_status = "alerting"
            next_fire = to_iso(now_dt + timedelta(minutes=int(cur["interval_min"])))

        with self._lock:
            self._conn.execute(
                """
                UPDATE reminders
                SET repeat_count=?, status=?, last_fired_at=?, next_fire_at=?, updated_at=?
                WHERE id=?
                """,
                (new_count, new_status, now_s, next_fire, now_s, reminder_id),
            )
            self._conn.commit()
        self.log_event(
            reminder_id,
            "fired",
            f"Poging {new_count}/{cur['max_repeats']} ({cur['mode']}), volgende: {next_fire if new_status=='alerting' else 'verlopen'}",
            tz_name,
        )
        return self.get_reminder(reminder_id)

    def defer_for_quiet_hours(self, reminder_id: str, resume_dt: datetime, tz_name: str = "Europe/Amsterdam") -> None:
        now_s = to_iso(now_tz(tz_name))
        res_s = to_iso(resume_dt)
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET next_fire_at=?, updated_at=? WHERE id=?",
                (res_s, now_s, reminder_id),
            )
            self._conn.commit()
        self.log_event(reminder_id, "quiet_deferred", f"Uitgesteld tot einde stilte-uren: {res_s}", tz_name)

    def accept_reminder(self, reminder_id: str, tz_name: str = "Europe/Amsterdam") -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        """Markeert melding als geaccepteerd. Plant bij terugkerende reminders direct de volgende in."""
        cur = self.get_reminder(reminder_id)
        if not cur:
            return None, None
        now_dt = now_tz(tz_name)
        now_s = to_iso(now_dt)
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET status='accepted', accepted_at=?, updated_at=? WHERE id=?",
                (now_s, now_s, reminder_id),
            )
            self._conn.commit()
        self.log_event(reminder_id, "accepted", f"Geaccepteerd na {cur['repeat_count']} melding(en)", tz_name)

        next_item = None
        if cur["recurrence"] != "eenmalig" and cur["source"] == "handmatig":
            base_dt = from_iso(cur["due_at"], tz_name) or now_dt
            nxt_dt = compute_next_recurrence(base_dt, cur["recurrence"])
            while nxt_dt and nxt_dt <= now_dt:
                nxt_dt = compute_next_recurrence(nxt_dt, cur["recurrence"])
            if nxt_dt:
                next_item = self.create_reminder(
                    {
                        "source": "handmatig",
                        "category": cur["category"],
                        "title": cur["title"],
                        "message": cur["message"],
                        "tts_text": cur["tts_text"],
                        "mode": cur["mode"],
                        "due_at": to_iso(nxt_dt),
                        "interval_min": cur["interval_min"],
                        "max_repeats": cur["max_repeats"],
                        "snooze_min": cur["snooze_min"],
                        "recurrence": cur["recurrence"],
                        "ignore_quiet": cur["ignore_quiet"],
                    },
                    tz_name,
                )
        return self.get_reminder(reminder_id), next_item

    def snooze_reminder(self, reminder_id: str, minutes: Optional[int] = None, tz_name: str = "Europe/Amsterdam") -> Optional[dict[str, Any]]:
        cur = self.get_reminder(reminder_id)
        if not cur:
            return None
        snz = max(1, min(240, int(minutes or cur["snooze_min"] or 10)))
        now_dt = now_tz(tz_name)
        nxt = to_iso(now_dt + timedelta(minutes=snz))
        now_s = to_iso(now_dt)
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET status='snoozed', next_fire_at=?, updated_at=? WHERE id=?",
                (nxt, now_s, reminder_id),
            )
            self._conn.commit()
        self.log_event(reminder_id, "snoozed", f"+{snz} min (tot {nxt})", tz_name)
        return self.get_reminder(reminder_id)

    def mark_external_completed_gone(self, source: str, active_external_ids: set[str], tz_name: str = "Europe/Amsterdam") -> int:
        """Accepteert automatisch externe taken (To Do / Notion) die in de bron zelf zijn afgerond."""
        now_s = to_iso(now_tz(tz_name))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, external_id FROM reminders WHERE source = ? AND status IN ('pending', 'alerting', 'snoozed') AND external_id IS NOT NULL",
                (source,),
            ).fetchall()
            closed = 0
            for r in rows:
                if r["external_id"] not in active_external_ids:
                    self._conn.execute(
                        "UPDATE reminders SET status='accepted', accepted_at=?, updated_at=? WHERE id=?",
                        (now_s, now_s, r["id"]),
                    )
                    closed += 1
            if closed:
                self._conn.commit()
            return closed

    def prune_old(self, keep_days: int = 14, tz_name: str = "Europe/Amsterdam") -> None:
        cutoff = to_iso(now_tz(tz_name) - timedelta(days=keep_days))
        with self._lock:
            self._conn.execute(
                "DELETE FROM reminders WHERE status IN ('accepted', 'expired') AND updated_at < ?",
                (cutoff,),
            )
            self._conn.execute(
                "DELETE FROM event_log WHERE ts < ?",
                (cutoff,),
            )
            self._conn.commit()

    # ------------------------------------------------------------------ Event log
    def log_event(self, reminder_id: Optional[str], action: str, detail: str = "", tz_name: str = "Europe/Amsterdam") -> None:
        ts = to_iso(now_tz(tz_name))
        with self._lock:
            self._conn.execute(
                "INSERT INTO event_log(ts, reminder_id, action, detail) VALUES(?, ?, ?, ?)",
                (ts, reminder_id, action, detail),
            )
            self._conn.commit()

    def get_recent_logs(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM event_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
