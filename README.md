# HA Meldingsmotor (Home Assistant Add-on)

Centrale meldingsmotor voor doorlopende telefoonmeldingen op een Android-telefoon via de Home Assistant Companion App. Blijft herhalen met een vrij instelbaar interval totdat je op **✅ Accepteren** tikt (of **💤 Snooze** kiest), met keuze per categorie en per melding tussen **🔔 Alarm** en **🔊 Stem (TTS)**.

## Functies
- **Doorlopend melden tot accepteren** (ook onderweg op 4G/5G via je externe HA-URL en als je pc uit staat).
- **Twee meldingsvormen**:
  - **Alarm**: harde melding via Android `alarm_stream` + krachtig trillen, zonder spraak.
  - **Stem**: melding op kanaal `meldingsmotor_stem` + spraakweergave van titel/tijd via TTS op `alarm_stream`.
- **Instelbaar herhaalinterval**: standaard per categorie (Outlook, To Do, Notion, losse reminder, apparaat) én per losse melding via het HA-paneel of een tag in de titel (`[stem]`, `[alarm]`, `[5m]`, `[voor:15m]`, `[dringend]`, `[stil]`).
- **Bronnen**:
  1. **Outlook-agenda** (Microsoft Graph OAuth2 Device Code Flow, of direct via Outlook ICS-link).
  2. **Microsoft To Do** (leest taken/reminders; kan bij Accepteren de taak direct afronden).
  3. **Notion Taken & Privé Taken** (leest openstaande taken met tijdstip, tag of Urgentie Hoog).
  4. **Losse reminders** (invoeren via het **Meldingen**-paneel in de Home Assistant-app op telefoon of desktop).
  5. **Wasmachine / Droger / HA-automatiseringen** via het HA-event `meldingsmotor_nieuw`.

## Installatie in Home Assistant OS
1. Open Home Assistant → **Instellingen → Add-ons → Add-on-winkel → ⋮ (rechtsboven) → Opslagplaatsen (Repositories)**.
2. Voeg toe: `https://github.com/RobBasten/ha-meldingsmotor`
3. Ververs de winkel, open **Meldingsmotor** en klik op **Installeren**.
4. Vul bij **Configuratie** je doeltelefoon (`notify.mobile_app_...`) in, zet **Weergeven in zijbalk** en **Starten bij opstarten** aan, en klik op **Starten**.
5. Open **Meldingen** in de zijbalk en druk op **🔔 Test Alarm** en **🔊 Test Stem**.

## Android-tip (éénmalig)
Na de eerste **Test Stem** verschijnt op Android het notificatiekanaal `meldingsmotor_stem` onder *Instellingen → Apps → Home Assistant → Meldingen → Meldingscategorieën*. Zet het geluid van `meldingsmotor_stem` optioneel op *Stil* (of korte ping), zodat alleen de gesproken stem helder klinkt zonder alarmtoon erdoorheen.

## Bronnen koppelen
- **Microsoft 365 (Outlook + To Do)**: maak in Microsoft Entra (`entra.microsoft.com` → App-registraties) een app met *Openbare clientstromen toestaan = Ja* en gedelegeerde Graph-rechten `Calendars.Read`, `Tasks.ReadWrite`, `User.Read`, `offline_access`. Vul de **Client ID** in het paneel in en klik op **Koppel Microsoft 365**.
- **Outlook ICS (snelle start)**: deel je Outlook-agenda als ICS-link en plak de URL bij *Koppelingen & Instellingen*.
- **Notion**: voeg je interne integratie toe via *Connections* op de databases **Taken** en **Privé Taken** en vul het `ntn_...`-token en de database-ID's in.
