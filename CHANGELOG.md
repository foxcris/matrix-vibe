# CHANGELOG (matrix-vibe)

Keep-a-Changelog-Format. Releases folgen SemVer (`vMAJOR.MINOR.PATCH`,
annotierte Tags); ein Release-Tag verweist auf einen Commit mit
CHANGELOG-Eintrag.

## [Unreleased]

### Added

- Initialer Stand aus ansible-setup (`matrix-vibe/`) übernommen:
  Bot (Modi bot/hook/relay), E2EE-Selbstheilung (Device-Keys,
  Recovery-Adoption), Device-Hygiene mit UIA-Delete, Multi-Instanz-
  Routing, Undecrypted-Warnung, persistente Pending-Notes.
- Projektstruktur nach project-template: AGENTS.md, docs/
  (requirements/test-plan/architecture/data-protection/project-facts),
  Meta-Test, CI (ruff + pytest + trivy).
- Neue Tests: Bot-Subprozess (Timeout/Answer/Chunking), UIA-Delete-Flow,
  `!check`-Exit-Pfad, Recovery-Order, Trust-Report, Verify-Request,
  Check-Remediation, Instanz-Dispatch-Filter, Hook-Posting, Relay-CLI,
  Store-Permissions, Startup-Wiring; Integration-Skelett (env-gated).
