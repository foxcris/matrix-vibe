# Projekt-Fakten (matrix-vibe)

Projektspezifisches Wissen ohne Regel-Charakter.

## Umgebung

- Homeserver: `https://matrix.boehme.cologne` (Synapse auf dmz,
  MDAD-Playbook als Submodule in ansible-setup)
- Raum: `!ak23cYTCH-HA2sc79bXaSgOFSC5F8rMA5KYoj6mRBMk`
  (Alias `#vibe:boehme.cologne`)
- Bot-Account: `@vibe:boehme.cologne`; Instanzen auf volker-arch
  (Default) und volker-arch-ki (192.168.2.99 — DNS-Name nicht immer
  auflösbar, ggf. per IP)
- Deploy-Kopie: `~/.vibe/matrix/` (ansible-setup, Tag `setup-matrix-vibe`)

## SDK-Besonderheiten (matrix-sdk-python 0.18, FFI)

- `import matrix_sdk_python as sdk`; Crypto/E2EE via matrix-rust-sdk.
- Device-Keys werden nur **einmal pro Crypto-Store** hochgeladen —
  serverseitiger Verlust ist aus dem Store nicht heilbar (deshalb
  Store-Reset-Self-Heal, siehe REQ-003).
- `Encryption.recover(stored_recovery_key)` adoptiert die serverseitige
  Identity UND signiert das eigene Device (Signatur-Upload beobachtet) —
  daher Reihenfolge: recover VOR reset-Paths.
- Reply-Relation (`m.in_reply_to`, `m.thread`) im Live-Fall nicht über
  den SDK-Extraktor verfügbar — rohes Sync-Event lesen.
- FFI bietet keine direkte „sign own device"-API; Signing passiert
  implizit beim Identity-Import.
- Timeline `items`-API: UNSURE — Start-Scan deckt Fehler nur per Log ab.

## Historische Vorfälle (Details: ansible-setup/troubleshooting.md)

- 2026-12-20/21: Boot-Fenster-Lücke (Room-Key nie angekommen) →
  Undecrypted-Warnung + persistente Pending-Notes.
- 2026-12-25: Device-Keys serverseitig verloren + Identity-Violation
  blockte Key-Sharing still (nur `m.no_olm`-Withheld als Signal) →
  Self-Heal + Identity-Neu-Verifizierung.
- Cleanup-401-Loop (2026-12-18–21): UIA-Handling im Delete-Pfad fehlte.
