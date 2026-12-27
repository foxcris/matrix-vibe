# Datenschutz und Verschlüsselung (matrix-vibe)

## Verarbeitete Daten

- **Raumkommunikation:** der Bot liest verschlüsselte Nachrichten des
  Raums `#vibe` (entschlüsselt im RAM), um Kommandos zu erkennen.
- **Vibe-Subprozess:** der Prompt (Kommandotext) wird an die Vibe-CLI
  übergeben; Antworten werden in den Raum gepostet.
- **Keine Chatinhalte dauerhaft persistiert** — persistiert werden nur:
  Crypto-State (SDK-Store), Session-Routing (`sessions.json`),
  Relay-Dedupe (`posted-turns.json`), Warn-State
  (`undecrypted-pending.json`).

## Schutzmaßnahmen

- Transport TLS; Raumkommunikation E2EE (Megolm) — der Bot entschlüsselt
  nur mit seinem Device-Key.
- Secrets (`access_token`, Passwort, Recovery-Key) ausschließlich in
  `env` / `store/session.json` / `store/recovery.key`, jeweils 0600,
  deployt aus dem ansible-setup-Vault (nie im Repo).
- Logs: nur abgeleitete Fakten und Event-IDs — keine Nachrichtentexte,
  keine Tokens.
- Sessions-Routing-State enthält Prompt-Kurzkennungen, keine Inhalte.

## Datenminimierung / Löschung

- `sessions.json`-Einträge verfallen (Session-Ende/Cleanup).
- Crypto-Store-Reset (Self-Heal) verwirft lokalen Crypto-State;
  Room-Keys kommen aus dem Server-Backup zurück.
- Keine Kopien von Nachrichten jenseits der Verarbeitungsdauer.
