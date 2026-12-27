# Matrix-Integration für Vibe (matrix-vibe)

Spiegelt Vibe-Antworten in einen Matrix-Raum (post_llm-Hook) und erlaubt,
über Matrix `vibe -p` auszulösen. Ende-zu-Ende-Verschlüsselung über die
offiziellen matrix-rust-sdk-Python-Bindings (`matrix-sdk-python`, UniFFI) —
derselbe Crypto-Stack (matrix-sdk-crypto) wie Element: Olm/Megolm,
Cross-Signing (Bootstrap automatisch beim Login), interaktive SAS-Verifizierung
(der Bot nimmt Anfragen automatisch an und bestätigt die SAS-Emojis; der
Mensch vergleicht die Emojis in Element) sowie automatisches Room-Key-
Requesting/Key-Claiming.

Wird von `playbooks/arch.yaml` (Tag `setup-matrix-vibe`, Teil von `setup-all`)
auf den Arch-Hosts (volker-arch.lan, volker-arch-ki.lan) ausgerollt:

- `matrix_vibe_bot.py`, `test_matrix_vibe_bot.py`, `requirements.txt` → `~/.vibe/matrix/`
- Python-Venv `~/.vibe/matrix/venv` mit `matrix-sdk-python` (vorgebaute manylinux-Wheels, kein Rust-Toolchain nötig)
- Agent-Profil und Skill liegen in der zentralen Vibe-Quelle (siehe `AGENTS.md`):
  `vibe/agents/matrix-bot.toml` → `~/.vibe/agents/matrix-bot.toml` (via `VIBE_AGENT`),
  `vibe/skills/matrix-report/SKILL.md` → `~/.vibe/skills/matrix-report/SKILL.md`
  (beide deployt via generischer Sync, Tag `setup-vibe-skills`/`setup-matrix-vibe`)
- `hooks.toml.block` → Block in `~/.vibe/hooks.toml` (Marker: BEGIN/END matrix-report hook)
- `env.j2` → `~/.vibe/matrix/env` (0600, aus Vault-Variablen, `no_log`)
- `matrix-vibe-bot.service.j2` → `~/.config/systemd/user/matrix-vibe-bot.service` (enable --now)

## Vault-Variablen (secrets.yaml)

In `secrets.yaml` per `ansible-vault edit secrets.yaml` anlegen:

```yaml
vault_matrix_vibe_homeserver: "https://matrix.example.org"
vault_matrix_vibe_user_id: "@vibe-bot:example.org"
vault_matrix_vibe_password: "..."                        # empfohlen: Passwort-Login (Vorrang vor Token)
vault_matrix_vibe_access_token: ""                       # alternativ: Token (z. B. via Login-API mit initial_device_display_name)
vault_matrix_vibe_device_id: "..."        # optional, stabil halten
vault_matrix_vibe_room_id: "!abc...:example.org"
vault_matrix_vibe_admin_user: "@volker:example.org"  # optional, darf !trust
vault_matrix_vibe_allowed_senders: "@volker:example.org,@friend:example.org"  # optional
vault_matrix_vibe_command_prefix: "!vibe"             # optional
vault_matrix_vibe_agent: "matrix-bot"                 # Agent-Profil ~/.vibe/agents/matrix-bot.toml
vault_matrix_vibe_workdir: "/home/vbo"                # cwd des vibe-Subprozesses
vault_matrix_vibe_approval_policy: ""                 # z. B. "auto-approve" — ACHTUNG:
                                                      # Tool-Calls aus Matrix laufen dann ohne Rueckfrage
vault_matrix_vibe_recovery_key: "..."                 # Wiederherstellungsschluessel des Bot-Accounts
                                                      # (aus ~/.vibe/matrix/store/recovery.key); das Playbook
                                                      # legt ihn als ~/.vibe/matrix/recovery-key.vault ab
```

Der Recovery-Key ist die einzige Moeglichkeit, bei einem frischen Store (z. B.
nach Store-Verlust) die Cross-Signing-Keys des Bot-Accounts wiederzuerlangen,
ohne die Master-Key serverseitig zurueckzusetzen. Immer im Vault pflegen.

Der Bot startet `vibe -p <prompt> --agent matrix-bot`. Das Profil matrix-bot
enthält die hier gemeinsam erarbeiteten Konventionen (Repos, Ansible-Laufmuster
mit Vault, Git-Commit-Signatur, Node-RED-Sperre ohne Freigabe, .env nie lesen).

## Sicherheit

- **Sender-Allowlist:** Ohne `MATRIX_ALLOWED_SENDERS` darf nur `MATRIX_ADMIN_USER`
  Kommandos auslösen; ohne beides jeder im Raum (unsicher, wird beim Start geloggt).
- **vibe-Subprozess:** Läuft mit den Rechten des Users `vbo` in `VIBE_WORKDIR`.
  Ohne `VIBE_APPROVAL_POLICY` werden Tool-Calls, die Approval brauchen, in
  `vibe -p` abgelehnt.
- **Hook-Modus:** Teilt sich den Store mit dem Bot (`MATRIX_DATA_DIR`,
  Default `~/.vibe/matrix/store`; der Cross-Process-Lock der SDK serialisiert
  den Zugriff) und sendet damit als **signiertes Bot-Device** — sonst gäbe es
  pro Hook-Login ein neues unsigned Device und in Element die rote Warnung.
  Serialisiert zusätzlich über flock (`store/hook.lock`). Der Hook macht
  **keinen** klassischen Sync; der Hook-Prozess sendet nur (verschlüsselt).
- **Hook-Typ `post_llm` (nicht `post_agent`):** `post_agent` feuert erst beim
  Turn-Ende — interaktiv erst mit der nächsten User-Eingabe, daher käme jede
  Matrix-Nachricht einen Turn verspätet und die letzte Antwort gar nicht.
  `post_llm` feuert sofort nach jeder Modell-Antwort; der Bot filtert auf
  `finish_reason != "tool_call"` (nur finale Antworten) und dedupliziert über
  `store/hook-last.json`. Die aufgelöste Room-ID wird in `store/room-id.cache`
  gecacht (Alias-Auflösung ist ein langsamer Server-Call pro Hook-Lauf).
- **Sync-Architektur (bot-Modus):** Der SDK-Sync-Service (Sliding Sync, nativ)
  läuft für die Krypto-Pipeline (To-Device, Key-Gossiping, Key-Backup,
  Verifizierung). Neue Raum-Events werden **nicht** über die Sliding-Sync-
  Room-Liste erkannt (liefert auf unserem Server keine Live-Updates), sondern
  über einen Raw-`/sync`-Long-Poll ("Watchdog", 15 s Intervall); jedes neue
  Event wird per `timeline.get_event_timeline_item_by_event_id()` geholt und
  vom SDK entschlüsselt. Backlog wird nicht re-verarbeitet (Start bei „jetzt",
  RESET-Diffs des Timeline-Listeners werden übersprungen, Dedupe per Event-ID).
- **Kein klassischer `sync_once` auf dem Bot-Client:** Ein klassischer Sync
  schreibt ein `sync_token` in den Store, den die Sliding-Sync-Encryption-
  Connection danach als `extensions.to_device.since` sendet → 400
  ("should look like an int") → die Sync-Schleife stirbt. Falls der Store
  vergiftet ist: Bot stoppen, in `store/matrix-sdk-state.sqlite3` den
  `kv_blob`-Eintrag `sync_token` und in `store/matrix-sdk-crypto.sqlite3`
  den `kv`-Eintrag `next_batch_token` löschen, neu starten.
- **VIBE_BIN:** wird auf einen absoluten Pfad aufgelöst (systemd-User-Service
  hat ein minimales PATH ohne `~/.local/bin`).
- **Linger:** `loginctl enable-linger vbo` ist gesetzt, der Bot läuft auch ohne
  Login-Session. Crypto-Store unter `~/.vibe/matrix/store*` gehört ins Backup.

## Erstinbetriebnahme E2EE (Cross-Signing) — Fresh-Setup-Ablauf

Voraussetzungen: `MATRIX_AUTO_REQUEST_VERIFICATION` ist in `env` auf die Admin-User-ID
gesetzt (Default: `vault_matrix_vibe_admin_user`), `MATRIX_DEVICE_ID` bleibt **leer**.

1. Bot starten (`systemctl --user start matrix-vibe-bot`). Beim ersten Login:
   - stabile Device-ID wird generiert und in `store/device_id` abgelegt,
   - Session in `store/session.json`, Crypto-Store (SQLite) unter `store/`,
   - Cross-Signing wird automatisch bootstrapped (`auto_enable_cross_signing`),
   - der Bot stößt **einmalig** eine Nutzer-Verifizierung mit der Admin-User an
     (One-Shot über Marker-Datei `store/verified`).
2. In Element (Web/X) erscheint eine **eingehende Verifizierungsanfrage von @vibe** —
   annehmen, Emojis vergleichen (der Bot loggt sie: `SAS emojis (compare in Element!)`)
   und auf „stimmen überein" klicken. Der Bot bestätigt seine Seite automatisch.
   Log im Bot: `verification finished — trust established`, Marker `store/verified`
   wird geschrieben — Restarts stoßen nichts mehr an.
3. Cross-Signing-Bootstrap prüfen: Die SDK signiert das eigene Device nur beim
   vollstaendigen Bootstrap (`reset_identity`), nicht beim blossen Re-Login.
   Ist das Device serverseitig nicht mit dem Self-Signing-Key signiert (sichtbar
   an der roten Warnung in Element, siehe Fallstricke), einmalig manuell
   bootstrappen:
   `~/.vibe/matrix/venv/bin/python` mit einem Skript, das den Client aus
   `store/` baut und `enc.reset_identity()` + `handle.reset(AuthData.PASSWORD(
   AuthDataPasswordDetails(identifier="@vibe:server", password=...)))` aufruft
   (Bot dazu stoppen; danach `sync_token`/`next_batch_token` aus den
   SQLite-Stores löschen, siehe oben). Danach Recovery-Key neu aus
   `store/recovery.key` in den Vault uebertragen. Anschliessend verifiziert der
   Admin den Bot-Account erneut per SAS (neuer Master-Key).
4. Fertig: Das Bot-Device ist mit dem Self-Signing-Key signiert (Cross-Signing
   verifiziert) und bekommt Room-Keys.
5. Test im Raum: `!vibe Hallo, was kannst du?`
6. Hook testen: In Vibe eine beliebige Frage stellen — die finale Antwort
   erscheint im Raum. Skill: `/matrix-report` in Vibe laden.

### Bekannte Fallstricke (warum „Verifizierung fehlgeschlagen" passieren kann)

- **Device-Wucherung:** Jeder Login ohne stabile Device-ID erzeugt ein neues Device
  (Bot: `store/device_id`; Ad-hoc-Logins via API ohne display name erzeugen
  unbenannte Devices). Viele unverifizierte Devices → rote Warnung in Element.
  Abhilfe automatisch, Single Source of Truth ist `cleanup_keep_rule()` in
  `matrix_vibe_bot.py` (Keep: eigenes Device + `matrix-vibe-bot`-Devices mit
  last_seen < `MATRIX_CLEANUP_FRESH_HOURS` (48 h)):
  - **in-sync:** der Bot prüft alle `MATRIX_CLEANUP_EVERY_POLLS` (20) raw-sync-
    polls die Devices und löscht Stale/Fremde sofort (Fenster: Minuten)
  - **weekly Timer** als Fallback (Bot down): `matrix-vibe-device-cleanup.timer`
    → `matrix_vibe_bot.py cleanup` (deployt via `arch.yaml` Tag `setup-matrix-vibe`)
  - manuell: `~/.vibe/matrix/venv/bin/python ~/.vibe/matrix/matrix_vibe_bot.py cleanup dry-run`
- **Store wipen ohne Device löschen:** Die Device-ID bleibt serverseitig mit alten
  Keys belegt; `/keys/upload` schlägt dann mit 400 fehl („One time key … already
  exists") und das Device hat keine OTKs → Element kann keine Olm-Session aufbauen.
  Nie `store/` löschen, ohne das Device danach serverseitig zu löschen (Neuanlage
  mit derselben ID) oder eine frische Device-ID zu verwenden.
- **Element-Cache:** Nach Device-Änderungen Element neu laden (Ctrl+Shift+R), sonst
  arbeitet es mit einer veralteten Device-Liste.
- **Session-Store:** `store/session.json` älterer Bot-Versionen kann
  `sliding_sync_version: NONE` enthalten; beim Restore wird das automatisch
  auf `NATIVE` angehoben (Sliding Sync ist Pflicht für den Sync-Service).
- **Unverschlüsselte Events im Raum:** Sendet der Bot (oder ein Test per
  curl-API) `m.room.message` statt `m.room.encrypted`, kam das Event nicht
  aus dem SDK-Send-Queue (Verschlüsselung aktiv, solange der Raum E2EE ist)
  — z. B. bei direkten API-Testaufrufen.
- **„Vom Besitzer nicht verifiziertes Gerät" (rotes Ausrufezeichen in Element):**
  Element verifiziert seit 2025 keine einzelnen Devices mehr, sondern den
  Nutzer — das Bot-Device muss daher mit dem Self-Signing-Key des Bot-Accounts
  signiert sein. Die 0.18.0-Bindings haben keine Sign-API und signieren das
  Device nur beim vollen Bootstrap (`reset_identity`), nicht beim Re-Login mit
  wiederhergestellter Identity. Abhilfe: einmalig `reset_identity` ausfuehren
  (siehe Fresh-Setup-Ablauf Schritt 3) — danach Recovery-Key in den Vault
  uebertragen und den Bot-Account in Element per SAS neu verifizieren. Ist das
  Device signiert und der Master-Key des Bots verifiziert, verschwindet die
  Warnung nach einem Element-Reload.

### Relay-Schalter pro Session (opt-in)

Antworten werden nur gespiegelt, wenn das Relay für die Session aktiv ist
(Standard: AUS). Umschalten mit dem Skill `/matrix-relay on|off|status`
(→ `matrix_vibe_bot.py relay on|off|status`, Marker-Datei
`store/relay/<session-id>.on`, Session-Erkennung über den Prozessbaum).
Bot-Antworten auf `!vibe …` werden immer zugestellt (`MATRIX_RELAY=1` im
Subprozess des Bots).

### Session-IDs und Routing

- Jede in den Raum gepostete Antwort trägt ein Präfix `[s:xxxxxxxx]` — die
  ersten 8 Zeichen der Vibe-Session-ID, aus der sie stammt (geschrieben vom
  post_llm-Hook; Mapping kurz→voll in `store/sessions.json`).
- `!vibe [s:xxxxxxxx] Frage` routet die Frage an genau diese Session
  (`vibe --resume <id> -p ...`) statt eine neue One-Shot-Session zu starten.
  Unbekannter Token → Fehlermeldung im Raum.
- **Reply-Routing:** Antwortet man in Element per „Reply" auf eine Bot-Antwort
  (m.in_reply_to oder Thread-Antwort, m.thread), liest der Bot das `[s:...]`-
  Token aus der beantworteten Nachricht und routet automatisch dorthin.
  Ein explizites `[s:...]` im Befehl gewinnt Vorrang.
- **Reply ohne Präfix (seit 2026-12-16):** Ein Reply auf eine Nachricht des
  Bots gilt auch **ohne** `!vibe`-Präfix als Kommando — die Session der
  beantworteten Nachricht wird fortgesetzt. Gilt nur für Replies auf
  Nachrichten des **eigenen** Bots (keine Doppel-Antworten bei mehreren
  Instanzen im Raum); auf Nachrichten einer anderen Instanz weiterhin mit
  `!vibe@<instance> …` antworten.
- Ohne Token startet jeder `!vibe`-Befehl wie bisher eine **neue** Session.
  Nachrichten ohne `!vibe`-Präfix, die kein Reply auf eine Bot-Nachricht
  sind, werden ignoriert.
- **Empfangs-Bestätigung:** Jedes Kommando (auch ein Reply auf eine
  Bot-Antwort) bekommt sofort ein `…` als Ack. Sobald die finale Antwort
  gepostet wird, wird der Ack **redactet** (gelöscht) — bleibt die Antwort
  aus, räumt der Bot den Ack nach 15 min selbst weg.
- Der Bot selbst postet die Antwort nur als Fallback, wenn der Hook sie nicht
  geliefert hat (erkennbar an `store/hook-last.json`) — sonst käme sie doppelt.

### Multi-Instanz-Betrieb (z. B. volker-arch + volker-arch-ki)

Läuft der Bot auf mehreren Hosts (gleiches Bot-User, eigener Store/Device pro
Host), darf nicht jede Instanz jedes Kommando beantworten. Env-Variablen
(deployt via `env.j2` aus `arch.yaml`):

- `MATRIX_INSTANCE_NAME` — Name dieser Instanz (Default: Hostname ohne Domain)
- `MATRIX_DEFAULT_INSTANCE` — Instanz, die ungetaggte `!vibe …` annimmt
- `MATRIX_INSTANCES` — komma-separierte Liste bekannter Instanzen

Verhalten: `!vibe@<instanz> <prompt>` wird nur von der genannten Instanz
bearbeitet; ungetaggtes `!vibe <prompt>` nur von der Default-Instanz. Damit
antwortet auf ein Kommando immer genau eine Instanz. Antworten tragen das
Präfix `[<instanz> s:xxxxxxxx]`; Session-Tokens sind `[<instanz> s:xxxx]`
oder `[s:xxxx@<instanz>]` — ein Token mit fremder Instanz wird von den anderen
Instanzen ignoriert (Resume geht ohnehin nur auf dem Host der Session).
Unbekannter Instanz-Tag → Default-Instanz antwortet mit der Liste bekannter
Instanzen.

### Manuelle Befehle im Raum

- `!trust` (nur `MATRIX_ADMIN_USER`): zeigt den Cross-Signing-Verifikationsstatus.
- `!verify` (Allowlist): Bot stößt Nutzer-Verifizierung mit dem Absender an.
- `!vibe status`: **jede** Instanz antwortet mit ihrem Zustand
  (`[<instanz>] status: instance=…, device=…, uptime=…, cmds=…, last_cmd=…, sync: ok … | last error …`).
  Ungetaggt antworten alle — eine fehlende Antwort = Instanz down (Error-Handling:
  Status aller parallelen Instanzen mit einem Befehl abfragen). Getaggt
  (`!vibe@<instanz> status`) antwortet nur die angesprochene Instanz.

## Manueller Betrieb (ohne Ansible)

```sh
pip install -r requirements.txt
python3 -m pytest test_matrix_vibe_bot.py -q
MATRIX_HOMESERVER=... MATRIX_USER_ID=... MATRIX_PASSWORD=... MATRIX_ROOM_ID=... \
  python3 matrix_vibe_bot.py bot
```

Hinweis: Der Bot legt seinen Session-/Crypto-Store (SQLite) unter
`MATRIX_DATA_DIR` (Default `~/.vibe/matrix/store`) ab — Bot- und Hook-Modus
teilen sich diesen Store. `MATRIX_HOOK_DATA_DIR` kann optional einen separaten
Hook-Store erzwingen. Der Store gehört ins Backup.
