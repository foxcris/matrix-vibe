# Architektur (matrix-vibe)

## Bausteine

```
Matrix-Raum #vibe:boehme.cologne (E2EE)
        │ m.room.encrypted
        ▼
matrix_vibe_bot.py — ein Prozess, drei Modi
├── bot    : Daemon (systemd --user, matrix-vibe-bot.service)
│            Raw-Sync-Watchdog + Timeline-Listener → handle_message
│            → Sonderkommandos direkt / sonst vibe-Subprozess
├── hook   : post_agent-One-shot (Vibe-Antwort → Raum, Relay-Dedupe)
└── relay  : CLI on|off|status (Relay-Flag je Session in sessions.json)
```

## Datenflüsse

- **Kommando (Raum → Vibe):** `!vibe`-Nachricht → Decrypt (SDK) →
  Absender-Filter → Kommando-Parse (Präfix + Instanz-Tag) → Session-
  Routing (`[s:xxxx]`-Token / Reply-Relation) → `vibe -p`-Subprozess
  (smart-approve, Timeout) → Antwort gechunkt zurück in den Raum.
- **Relay (Vibe → Raum):** post_agent-Hook liest Session/Turn aus Env,
  dedupliziert über `posted-turns.json`, postet mit `[s:xxxxxxxx]`.
- **Crypto-Selbstheilung:** Startup/`!check` → `keys/query` (Ist-Zustand)
  → bei fehlenden Device-Keys Store-Reset + Exit 76 (systemd restart)
  → frischer Store: Keys hochladen, Identity via `recovery.key`
  adoptieren, SDK signiert eigenes Device, Room-Keys aus Backup.

## Persistenz (store/)

| Datei | Zweck | Secret |
|---|---|---|
| `session.json` | access_token, device_id | ja (0600) |
| `recovery.key` | SSSS-Recovery | ja (0600) |
| `matrix-sdk-crypto.sqlite3` | Crypto-State (SDK) | ja |
| `sessions.json` | Session-Routing (Kurz-IDs) | nein |
| `posted-turns.json` | Relay-Dedupe | nein |
| `undecrypted-pending.json` | Warn-State | nein |

## Betrieb (Deploy-Vertrag zu ansible-setup)

- Deploy: Playbook `arch.yaml`, Tag `setup-matrix-vibe` — kopiert Code,
  Tests, Templates nach `~/.vibe/matrix/`, baut venv, deplyt env
  (Vault), systemd-Units + Recovery-Key, läuft die Tests.
- **Änderungen immer hier im Repo** — die Deploy-Kopie wird überschrieben.
- Multi-Instanz: zwei Hosts (volker-arch, volker-arch-ki) teilen sich
  den Bot-Account; Instanz-Name via `MATRIX_INSTANCE_NAME`, Default via
  `MATRIX_DEFAULT_INSTANCE`.
