# Anforderungsdokumentation (matrix-vibe)

Soll-Registry des Matrix-Bots. Jede REQ nennt eine prüfbare Verifikation;
der Meta-Test erzwingt die Pflege.

## Format

| ID | Titel | Beschreibung | Status | Abgedeckt durch |
|----|-------|--------------|--------|-----------------|
| REQ-### | … | … | aktiv/entwurf | TEST-### / VERIF-<art> |

## Verifikationsarten (VERIF-<art>)

- VERIF-pytest: pytest tests/ (CI-Job pytest)
- VERIF-integration: tests/test_integration.py mit MATRIX_VIBE_INTEGRATION=1
  (berührt den Live-Homeserver — manuell, nicht in CI)
- VERIF-manuell: manuelle Prüfung, Protokoll hier nachtragen

## Abgedeckte Anforderungen

| ID | Titel | Beschreibung | Status | Abgedeckt durch |
|----|-------|--------------|--------|-----------------|
| REQ-001 | Bot-Daemon | Modus `bot`: Daemon mit persistenter SQLite-Session (Device-ID stabil pro Host, `store/device_id`), synct den Raum `#vibe` per Raw-Sync-Watchdog + Timeline-Listener (Dedupe über Event-ID). | aktiv | TEST-010, TEST-900 |
| REQ-002 | E2EE | Alle Raumnachrichten verschlüsselt; Cross-Signing gebootstrapped, SAS wird auto-accepted, Recovery/SSSS via `store/recovery.key` (adoptieren statt reset). | aktiv | TEST-900 |
| REQ-003 | E2EE-Selbstheilung | `!check`-Selbstprüfung; fehlende Device-Keys serverseitig → Crypto-Store-Reset + Exit 76 (Check erst nach erstem Sync, Fail-open); fehlende Room-Keys → Backup-Import + Undecrypted-Warnung im Raum (persistente Pending-Notes). | aktiv | TEST-015 |
| REQ-010 | Kommando `!vibe <prompt>` | Führt `vibe -p <prompt>` als Subprozess aus (smart-approve, Timeout-Schutz), Antwort landet gechunkt im Raum mit Instanz-Tag. | aktiv | TEST-019 |
| REQ-011 | Kommando `!vibe@<instanz> <prompt>` | Routing an die genannte Instanz; Antworten tragen `[<instanz> s:…]`; fremde Instanz-Tags werden ignoriert (kein Doppel-Dispatch bei Multi-Instanz). | aktiv | TEST-011 |
| REQ-012 | Kommando `!vibe status` | Jede Instanz antwortet selbst mit `instance=, device=, uptime=, cmds=, last_cmd=, sync:` — fehlende Antwort = Instanz down. | aktiv | TEST-016 |
| REQ-013 | Kommando `!vibe help` | Statische Befehlsliste; antwortet die Default-Instanz bzw. die getaggte. | aktiv | TEST-016 |
| REQ-014 | Kommando `!vibe relay session` | Listet alle Sessions mit aktivem Relay als Kurz-Tokens `[s:xxxxxxxx]` (je Instanz). | aktiv | TEST-013 |
| REQ-015 | Kommando `!vibe relay session deactivate <id\|all>` | Deaktiviert das Relay der genannten Session(en) (Kurz-ID-Präfix passt; je Instanz oder via `!vibe@<instanz> …`). | aktiv | TEST-013 |
| REQ-016 | Kommando `!trust` | Nur Admin: meldet Verifizierungsstatus des eigenen Devices + des Senders (nur Auslesen, keine Änderung). | aktiv | TEST-017 |
| REQ-017 | Kommando `!verify` | Allowed-Senders/Admin: stößt SAS-Verifizierungsanfrage an den Sender (Emojis in Element). | aktiv | TEST-017 |
| REQ-018 | Kommando `!check` | Nur Admin: Signaturkette-Selbstprüfung inkl. Remediation (siehe REQ-003), Report im Raum. | aktiv | TEST-017 |
| REQ-019 | Absender-Beschränkung | Kommandos nur von `MATRIX_ALLOWED_SENDERS`/Admin; Admin-only-Kommandos (`!trust`, `!check`) zusätzlich auf `MATRIX_ADMIN_USER` begrenzt; sonstige Sender werden geloggt und ignoriert. | aktiv | TEST-017 |
| REQ-020 | Reply-Routing | Antwort auf eine **Bot-eigene** Nachricht gilt ohne `!vibe`-Präfix als Kommando (Resume der passenden Session); auf Nachrichten anderer Instanzen nur mit Präfix — keine Doppel-Antworten im Multi-Instanz-Betrieb. Reply-Relation wird roh aus dem Sync-Event gelesen (`m.in_reply_to` + `m.thread`), da der SDK-Extraktor sie live nicht liefert. | aktiv | TEST-012 |
| REQ-021 | Session-Routing | Routing-Token `[s:xxxxxxxx]` (Reply auf Bot-Antwort oder explizit im Prompt) resumed die passende Vibe-Session auf dem Host der Session; Kurz-Formen `[<instanz> s:xxxx]` / `[s:xxxx@<instanz>]` routen instanzgenau; komplette UUIDs werden vom Regex akzeptiert, von `lookup_session` aber nicht aufgelöst. | aktiv | TEST-011 |
| REQ-022 | Dispatch-Retry | Events, die per Raw-Sync ankommen aber (noch) nicht in der SDK-Timeline liegen, werden bis 10× im 1,5-s-Abstand wiederholt (Sliding-Sync-Race); korrupter Event-Cache (Event vom Server nicht holbar) → Exit 75 für sauberen Restart. | aktiv | TEST-010 |
| REQ-030 | Relay (Session → Raum) | Modus `hook` (post_agent): postet Session-Antworten mit `[s:xxxxxxxx]`-Präfix in den Raum; Dedupe über `posted-turns.json`; CLI `relay on\|off\|status`. | aktiv | TEST-013 |
| REQ-040 | Device-Hygiene | In-sync alle 20 Sync-Polls + weekly-Timer: löscht fremde/veraltete Devices am Bot-Account außer eigenem Device + frischen Bot-Devices (Fenster 14 d); UIA-Delete-Pfad (401 → Session → Retry mit Passwort). | aktiv | TEST-014, TEST-900 |
| REQ-100 | Datenminimierung | Keine Chatinhalte dauerhaft persistiert außer Session-Routing-State (`sessions.json`, `posted-turns.json`) und Crypto-Store; Secrets nur in `env`/`session.json` (0600), nie in Logs/Doku. | aktiv | TEST-020 |

## Traceability

TEST-IDs in `docs/test-plan.md`; der Meta-Test
`tests/test_requirements_coverage.py` erzwingt: jede REQ hat
„Abgedeckt durch" gefüllt.
