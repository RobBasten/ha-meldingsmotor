# Meldingsmotor — Gebruiksaanwijzing

Open **Meldingen** in de zijbalk van Home Assistant (op telefoon of pc) om reminders aan te maken, intervallen in te stellen en bronnen te koppelen.

## Meldingsvormen
- **🔔 Alarm**: melding op Android-kanaal `alarm_stream` met hard geluid en trillen, zonder spraak.
- **🔊 Stem**: melding op kanaal `meldingsmotor_stem` gevolgd door voorlezen via TTS op `alarm_stream`.

## Snelle tags in Outlook-, To Do- of Notion-titels
- `[stem]` — voorlezen via stem
- `[alarm]` — alleen alarmgeluid
- `[5m]` — herhaalinterval 5 minuten (1–240)
- `[voor:15m]` — 15 minuten vooraf melden
- `[dringend]` — negeer stilte-uren
- `[stil]` — sla dit item over

## Wasmachine / Droger koppelen
Laat een HA-automatisering het event `meldingsmotor_nieuw` vuren:
```yaml
event: meldingsmotor_nieuw
event_data:
  title: "Wasmachine is klaar!"
  message: "Witte was is klaar."
  tts_text: "De wasmachine is klaar!"
  category: apparaat
  mode: stem
  interval_min: 30
```
