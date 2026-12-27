# Testplan (matrix-vibe)

Fine-grained mapping: jede REQ auf konkrete Testklassen. Alle Unit-Tests
laufen im CI (`pytest tests/ -q`); TEST-900 nur manuell (Live-Homeserver).

| ID | Test | Art | Deckt ab |
|----|------|-----|----------|
| TEST-010 | TestDispatchEvent, TestDispatchEventRetry | pytest | REQ-001, REQ-022 |
| TEST-011 | TestSessionRouting, TestParseInstanceCommand (Dispatch-Filter für fremde Instanz-Tags liegt inline in handle_message — Abdeckung über TEST-900 + manuell) | pytest | REQ-011, REQ-021 |
| TEST-012 | TestReplyRouting | pytest | REQ-020 |
| TEST-013 | TestRelaySwitch, TestRelayDeactivate, TestRelayCli, TestHookPosting | pytest | REQ-014, REQ-015, REQ-030 |
| TEST-014 | TestCleanupKeepRule, TestCleanupUiaFlow | pytest | REQ-040 |
| TEST-015 | TestEvaluateSignatureChain, TestEvaluateSignatureChainSignedList, TestHealMissingDeviceKeysDecision, TestHealMissingDeviceKeys, TestOwnDeviceKeysPresent, TestCheckCommandReport, TestCheckCommandExitPath, TestRecoveryOrder | pytest | REQ-003 |
| TEST-016 | TestStatusText, TestHelpText | pytest | REQ-012, REQ-013 |
| TEST-017 | TestIsAllowedSender, TestParseCommand, TestTrustReport, TestVerifyRequest, TestCheckCommandRemediation | pytest | REQ-010, REQ-016, REQ-017, REQ-018, REQ-019 |
| TEST-018 | TestUndecryptedWarning, TestUndecryptedPendingPersistence | pytest | REQ-003 |
| TEST-019 | TestRunVibeTimeout, TestRunVibeAnswer, TestRunVibeChunking | pytest | REQ-010 |
| TEST-020 | TestStorePermissions | pytest | REQ-100 |
| TEST-001 | TestChunkMessage, TestVerificationDelegate, TestRoomTimelineListener, TestPendingAutoVerify, TestVerificationDelegateMarker (Basis-Bausteine) | pytest | unterstützend |
| TEST-900 | tests/test_integration.py (E2EE-Roundtrip, UIA-Delete live) | VERIF-integration | REQ-001, REQ-002, REQ-040 |
