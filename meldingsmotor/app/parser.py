"""Parser voor inline meldings-tags in titels/omschrijvingen en schone TTS-tekst."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


TAG_RE = re.compile(r"\[([^\[\]]+)\]")


@dataclass
class ParsedTags:
    clean_text: str
    mode: Optional[str] = None          # "alarm" | "stem" | "stil"
    interval_min: Optional[int] = None  # bijv. [5m] of [10min]
    lead_min: Optional[int] = None      # bijv. [voor:15m]
    max_repeats: Optional[int] = None   # bijv. [max:20]
    snooze_min: Optional[int] = None    # bijv. [snooze:10m]
    ignore_quiet: Optional[bool] = None # [dringend] of [kritiek]
    skip: bool = False                  # [stil] of [geen-melding]


def parse_inline_tags(text: str) -> ParsedTags:
    """Haalt bekende tags in blokhaken uit de tekst en geeft schone tekst + overrides terug."""
    raw = text or ""
    result = ParsedTags(clean_text=raw)
    spans_to_remove: list[tuple[int, int]] = []

    for m in TAG_RE.finditer(raw):
        token = m.group(1).strip().lower()
        matched = False

        if token in ("stem", "spraak", "tts"):
            result.mode = "stem"
            matched = True
        elif token in ("alarm", "geluid", "bel"):
            result.mode = "alarm"
            matched = True
        elif token in ("stille-melding", "zacht"):
            result.mode = "stil"
            matched = True
        elif token in ("stil", "geen-melding", "negeer", "skip"):
            result.skip = True
            matched = True
        elif token in ("dringend", "kritiek", "altijd", "24u"):
            result.ignore_quiet = True
            matched = True
        else:
            m_int = re.fullmatch(r"(\d{1,3})\s*(m|min|minuten)?", token)
            if m_int and m_int.group(2):
                val = max(1, min(240, int(m_int.group(1))))
                result.interval_min = val
                matched = True

            m_lead = re.fullmatch(r"(?:voor|lead)\s*[:=]\s*(\d{1,3})\s*(?:m|min)?", token)
            if m_lead:
                result.lead_min = max(0, min(1440, int(m_lead.group(1))))
                matched = True

            m_max = re.fullmatch(r"max\s*[:=]\s*(\d{1,3})", token)
            if m_max:
                result.max_repeats = max(1, min(200, int(m_max.group(1))))
                matched = True

            m_snz = re.fullmatch(r"snooze\s*[:=]\s*(\d{1,3})\s*(?:m|min)?", token)
            if m_snz:
                result.snooze_min = max(1, min(240, int(m_snz.group(1))))
                matched = True

        if matched:
            spans_to_remove.append(m.span())

    if spans_to_remove:
        pieces = []
        last = 0
        for s, e in spans_to_remove:
            pieces.append(raw[last:s])
            last = e
        pieces.append(raw[last:])
        cleaned = re.sub(r"\s{2,}", " ", "".join(pieces)).strip(" -–—:;,")
        result.clean_text = cleaned or raw.strip()
    else:
        result.clean_text = raw.strip()

    return result


def build_tts_text(title: str, category: str, event_time_hhmm: Optional[str] = None,
                   lead_min: int = 0, custom_tts: Optional[str] = None) -> str:
    """Bouwt een natuurlijk klinkende Nederlandse spreektekst zonder emoji's of tags."""
    base = (custom_tts or "").strip()
    if base:
        return _strip_emojis(base)

    clean_title = _strip_emojis(parse_inline_tags(title).clean_text)
    if category == "outlook":
        if event_time_hhmm and lead_min > 0:
            return f"Afspraak om {event_time_hhmm}: {clean_title}."
        if event_time_hhmm:
            return f"Afspraak om {event_time_hhmm}: {clean_title}."
        return f"Afspraak: {clean_title}."
    if category == "todo":
        return f"Herinnering: {clean_title}."
    if category == "offerte":
        return f"Offerte-concept staat klaar om te beoordelen: {clean_title}."
    if category == "notion":
        return f"Taak: {clean_title}."
    if category == "apparaat":
        return f"{clean_title}."
    return f"Herinnering: {clean_title}."


_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE00-\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)


def _strip_emojis(text: str) -> str:
    return re.sub(r"\s{2,}", " ", _EMOJI_RE.sub("", text)).strip()
