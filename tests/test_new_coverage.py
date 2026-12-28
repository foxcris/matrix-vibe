"""New coverage tests: bot subprocess, UIA delete flow, check/self-heal
exit paths, recovery order, trust/verify reports, relay CLI, hook posting,
store permissions. REQ references per docs/requirements.md / test-plan.md."""

import asyncio
import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

import matrix_vibe_bot as bot


def _fake_vibe(tmp_path, script):
    """Create a fake vibe executable shell script; returns its path."""
    p = tmp_path / "fake_vibe.sh"
    p.write_text("#!/bin/sh\n" + script + "\n")
    p.chmod(0o755)
    return str(p)


def _cfg(tmp_path, **over):
    base = {  # CHANGED: dict() call rewritten as literal (C408)
        "vibe_bin": str(tmp_path / "fake_vibe.sh"),
        "max_turns": 20,
        "vibe_agent": None,
        "vibe_approval_policy": "smart-approve",
        "vibe_workdir": None,
        "vibe_timeout_s": 10,
        "data_dir": tmp_path,
        "user_id": "@vibe:org",
        "device_id": "DEV1",
        "room_id": "!room:org",
        "max_chunk": 4000,
        "instance_name": None,
        "password": "pw",
        "homeserver": "https://hs.example",
    }
    base.update(over)
    return SimpleNamespace(**base)


# REQ-010 / TEST-019: subprocess execution -------------------------------


class TestRunVibeTimeout:
    # REQ-010: timeout kill produces the bracketed timeout answer.
    def test_timeout_kills_and_reports(self, tmp_path):
        cfg = _cfg(
            tmp_path, vibe_bin=_fake_vibe(tmp_path, "sleep 30"), vibe_timeout_s=1
        )
        result = asyncio.run(bot.run_vibe(cfg, "hallo"))
        assert result == "[vibe timed out after 1s]"


class TestRunVibeAnswer:
    # REQ-010: normal answer passes through; non-zero rc is prefixed.
    def test_answer_passthrough(self, tmp_path):
        cfg = _cfg(tmp_path, vibe_bin=_fake_vibe(tmp_path, "echo 'Antwort'"))
        assert asyncio.run(bot.run_vibe(cfg, "hallo")) == "Antwort"

    def test_nonzero_rc_prefixed(self, tmp_path):
        cfg = _cfg(tmp_path, vibe_bin=_fake_vibe(tmp_path, "echo 'boom' >&2; exit 3"))
        result = asyncio.run(bot.run_vibe(cfg, "hallo"))
        assert result.startswith("[vibe exited with rc=3]")
        assert "boom" in result

    def test_missing_binary_reported(self, tmp_path):
        cfg = _cfg(tmp_path, vibe_bin=str(tmp_path / "does-not-exist"))
        result = asyncio.run(bot.run_vibe(cfg, "hallo"))
        assert "vibe binary not found" in result

    def test_empty_output_reported(self, tmp_path):
        cfg = _cfg(tmp_path, vibe_bin=_fake_vibe(tmp_path, "true"))
        assert asyncio.run(bot.run_vibe(cfg, "hallo")) == "[vibe produced no output]"


class TestRunVibeChunking:
    # REQ-010: long answers are chunkable (chunk_message applied to output).
    def test_long_answer_chunkable(self, tmp_path):
        cfg = _cfg(
            tmp_path, vibe_bin=_fake_vibe(tmp_path, "printf 'x%.0s' $(seq 1 500)")
        )
        text = asyncio.run(bot.run_vibe(cfg, "hallo"))
        assert len(bot.chunk_message(text, 100)) > 1


# REQ-040 / TEST-014: UIA delete flow ------------------------------------


class TestCleanupUiaFlow:
    NOW = 1_800_000_000_000
    FRESH = 48 * 3600 * 1000
    BOT_FRESH = 336 * 3600 * 1000

    def _setup(self, tmp_path):
        (tmp_path / "device_id").write_text("OWN1")
        (tmp_path / "session.json").write_text('{"access_token": "tok"}')
        return bot._cfg if hasattr(bot, "_cfg") else None

    def test_uia_401_then_retry_with_session(self, tmp_path, monkeypatch):
        cfg = SimpleNamespace(
            data_dir=tmp_path,
            user_id="@vibe:org",
            password="pw",
            homeserver="https://hs.example",
        )
        (tmp_path / "device_id").write_text("OWN1")
        (tmp_path / "session.json").write_text('{"access_token": "tok"}')
        now = self.NOW
        devices = {
            "devices": [
                {
                    "device_id": "OWN1",
                    "display_name": "matrix-vibe-bot",
                    "last_seen_ts": now,
                },
                {
                    "device_id": "OLD1",
                    "display_name": None,
                    "last_seen_ts": now - 100 * 24 * 3600_000,
                },
            ]
        }
        calls = []

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            calls.append((req.full_url, req.data))
            if req.full_url.endswith("/devices"):
                return _Resp(json.dumps(devices).encode())
            body = json.loads(req.data.decode())
            if "auth" not in body:
                raise urllib.error.HTTPError(
                    req.full_url,
                    401,
                    "Unauthorized",
                    None,
                    io.BytesIO(
                        b'{"session": "SESS", "flows": '
                        b'[{"stages": ["m.login.password"]}]}'
                    ),
                )
            return _Resp(b"{}")

        monkeypatch.setattr(bot.urllib.request, "urlopen", fake_urlopen)
        # env defaults: 48h fresh window, 336h bot window — set env vars
        # deterministically for the test.
        monkeypatch.setattr(bot, "env", lambda k, default=None, required=False: default)
        deleted = bot._cleanup_devices(cfg, dry_run=False)
        assert deleted == 1
        # Second delete_devices call carries the UIA session + password.
        auth_calls = [c for c in calls if "delete_devices" in c[0]]
        assert len(auth_calls) == 2
        auth = json.loads(auth_calls[1][1].decode())["auth"]
        assert auth["session"] == "SESS"
        assert auth["type"] == "m.login.password"

    def test_uia_401_without_session_aborts(self, tmp_path, monkeypatch):
        cfg = SimpleNamespace(
            data_dir=tmp_path,
            user_id="@vibe:org",
            password="pw",
            homeserver="https://hs.example",
        )
        (tmp_path / "device_id").write_text("OWN1")
        (tmp_path / "session.json").write_text('{"access_token": "tok"}')
        devices = {
            "devices": [
                {
                    "device_id": "OLD1",
                    "display_name": None,
                    "last_seen_ts": 1_800_000_000_000 - 100 * 24 * 3600_000,
                }
            ]
        }

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            if req.full_url.endswith("/devices"):
                return _Resp(json.dumps(devices).encode())
            raise urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", None, io.BytesIO(b'{"flows": []}')
            )

        monkeypatch.setattr(bot.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(bot, "env", lambda k, default=None, required=False: default)
        assert bot._cleanup_devices(cfg, dry_run=False) == -1


# REQ-003 / TEST-015: check exit path + recovery order --------------------


class _AsyncRecorder:
    def __init__(self, result=None, raise_exc=None):
        self.calls = []
        self.result = result
        self.raise_exc = raise_exc

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)
        if self.raise_exc:
            raise self.raise_exc
        return self.result


class TestCheckCommandExitPath:
    # REQ-003: own device missing from keys/query + heal applies -> exit 76.
    def test_exit_76_when_healed(self, tmp_path, monkeypatch):
        (tmp_path / "device_id").write_text("DEV1")
        cfg = _cfg(tmp_path)
        enc = SimpleNamespace(
            user_identity=_AsyncRecorder(result=None),
            recovery_state=lambda: SimpleNamespace(name="ENABLED"),
            backup_state=lambda: SimpleNamespace(name="ENABLED"),
        )
        client = SimpleNamespace(encryption=lambda: enc)
        monkeypatch.setattr(
            bot, "_query_signature_chain", lambda c: {"device_keys": {cfg.user_id: {}}}
        )
        monkeypatch.setattr(bot, "heal_missing_device_keys", lambda c: True)
        posted = []
        monkeypatch.setattr(
            bot,
            "send_text",
            lambda client, room, text, chunk: posted.append(text) or asyncio.sleep(0),
        )
        monkeypatch.setattr(
            bot.os,
            "_exit",
            lambda code: (_ for _ in ()).throw(RuntimeError(f"exit:{code}")),
        )
        with pytest.raises(RuntimeError, match="exit:76"):
            asyncio.run(bot.check_command(cfg, client))
        assert any("self-healing" in p for p in posted)

    def test_no_exit_when_heal_not_applicable(self, tmp_path, monkeypatch):
        (tmp_path / "device_id").write_text("DEV1")
        cfg = _cfg(tmp_path)
        enc = SimpleNamespace(
            user_identity=_AsyncRecorder(result=None),
            recovery_state=lambda: SimpleNamespace(name="ENABLED"),
            backup_state=lambda: SimpleNamespace(name="ENABLED"),
        )
        client = SimpleNamespace(encryption=lambda: enc)
        monkeypatch.setattr(
            bot, "_query_signature_chain", lambda c: {"device_keys": {cfg.user_id: {}}}
        )
        monkeypatch.setattr(bot, "heal_missing_device_keys", lambda c: False)
        monkeypatch.setattr(bot, "send_text", lambda *a: asyncio.sleep(0))
        monkeypatch.setattr(
            bot.os,
            "_exit",
            lambda code: (_ for _ in ()).throw(RuntimeError(f"exit:{code}")),
        )
        report = asyncio.run(bot.check_command(cfg, client))
        assert "no uploaded keys" in report


class TestRecoveryOrder:
    # REQ-002/003: recover() with the stored key runs BEFORE any
    # enable_recovery/reset — the server-side identity is adopted.
    def test_recover_first_with_stored_key(self, tmp_path):
        (tmp_path / "recovery.key").write_text("RKSTORED\n")
        enc = SimpleNamespace(
            recovery_state=lambda: SimpleNamespace(name="INCOMPLETE"),
            recover=_AsyncRecorder(result=None),
            enable_recovery=_AsyncRecorder(raise_exc=AssertionError("must not run")),
        )
        client = SimpleNamespace(encryption=lambda: enc)
        asyncio.run(bot.ensure_recovery(client, tmp_path))
        assert enc.recover.calls == [("RKSTORED",)]
        assert enc.enable_recovery.calls == []

    def test_recover_failure_falls_back(self, tmp_path):
        (tmp_path / "recovery.key").write_text("BROKEN\n")
        enc = SimpleNamespace(
            recovery_state=lambda: SimpleNamespace(name="INCOMPLETE"),
            recover=_AsyncRecorder(raise_exc=RuntimeError("bad key")),
            enable_recovery=_AsyncRecorder(result="NEWKEY"),
            enable_backups=_AsyncRecorder(result=None),
            reset_recovery_key=_AsyncRecorder(result="RK2"),
        )
        client = SimpleNamespace(encryption=lambda: enc)
        asyncio.run(bot.ensure_recovery(client, tmp_path))
        assert enc.enable_recovery.calls  # fallback ran
        assert (tmp_path / "recovery.key").read_text().strip() == "NEWKEY"


class TestStorePermissions:
    # REQ-100: recovery artifacts are written 0600.
    def test_recovery_files_0600(self, tmp_path):
        enc = SimpleNamespace(
            recovery_state=lambda: SimpleNamespace(name="INCOMPLETE"),
            enable_recovery=_AsyncRecorder(result="NEWKEY"),
        )
        client = SimpleNamespace(encryption=lambda: enc)
        asyncio.run(bot.ensure_recovery(client, tmp_path))
        for name in ("recovery.passphrase", "recovery.key"):
            f = tmp_path / name
            assert f.exists()
            assert f.stat().st_mode & 0o777 == 0o600


# REQ-016 / TEST-017: trust report ----------------------------------------


class TestTrustReport:
    def _client(self, ident=None, state_name="VERIFIED", fail=False):
        enc = SimpleNamespace(
            verification_state=lambda: SimpleNamespace(name=state_name),
            user_identity=_AsyncRecorder(result=ident),
        )
        if fail:

            def boom(*a, **k):
                raise RuntimeError("kaputt")

            enc.verification_state = boom
        return SimpleNamespace(encryption=lambda: enc)

    def test_verified_state_reported(self):
        ident = SimpleNamespace(is_verified=lambda: True)
        text = asyncio.run(
            bot.verification_status_text(self._client(ident=ident), "@foxcris:org")
        )
        assert "VERIFIED" in text and "verified" in text

    def test_unverified_identity_reported(self):
        ident = SimpleNamespace(is_verified=lambda: False)
        text = asyncio.run(
            bot.verification_status_text(self._client(ident=ident), "@foxcris:org")
        )
        assert "NOT verified" in text

    def test_missing_identity_reported(self):
        text = asyncio.run(
            bot.verification_status_text(self._client(ident=None), "@foxcris:org")
        )
        assert "no cross-signing identity" in text

    def test_error_fail_soft(self):
        text = asyncio.run(
            bot.verification_status_text(self._client(fail=True), "@foxcris:org")
        )
        assert "unavailable" in text


# REQ-017/018 / TEST-017: check remediation branches -----------------------


class TestCheckCommandRemediation:
    def _cfg_client(self, tmp_path, identity=None, recovery="UNKNOWN", devices=None):
        (tmp_path / "device_id").write_text("DEV1")
        cfg = _cfg(tmp_path)
        enc = SimpleNamespace(
            user_identity=_AsyncRecorder(result=identity),
            recovery_state=lambda: SimpleNamespace(name=recovery),
            backup_state=lambda: SimpleNamespace(name="ENABLED"),
            reset_identity=_AsyncRecorder(result=None),
        )
        client = SimpleNamespace(encryption=lambda: enc)
        monkeypatch_this = {
            "cfg": cfg,
            "enc": enc,
            "client": client,
            "devices": devices or {},
        }
        return monkeypatch_this

    def test_unsigned_no_siblings_resets_identity(self, tmp_path, monkeypatch):
        state = self._cfg_client(
            tmp_path, identity=SimpleNamespace(), recovery="ENABLED"
        )
        cfg, client = state["cfg"], state["client"]
        monkeypatch.setattr(
            bot,
            "_query_signature_chain",
            lambda c: {
                "device_keys": {
                    cfg.user_id: {
                        "DEV1": {
                            "keys": {"ed25519:DEV1": "k"},
                            "signatures": {cfg.user_id: {}},
                        }
                    }
                }
            },
        )
        monkeypatch.setattr(bot, "ensure_cross_signing", _AsyncRecorder())
        monkeypatch.setattr(bot, "ensure_recovery", _AsyncRecorder())
        monkeypatch.setattr(bot, "_heal_recovery", _AsyncRecorder())
        monkeypatch.setattr(bot, "_wait_until_signed", _AsyncRecorder(result=True))
        monkeypatch.setattr(bot, "send_text", lambda *a: asyncio.sleep(0))
        report = asyncio.run(bot.check_command(cfg, client))
        assert state["enc"].reset_identity.calls
        assert "signed by the new self-signing key" in report

    def test_missing_identity_bootstraps(self, tmp_path, monkeypatch):
        state = self._cfg_client(tmp_path, identity=None, recovery="ENABLED")
        cfg, client = state["cfg"], state["client"]
        boot = _AsyncRecorder()
        monkeypatch.setattr(bot, "ensure_cross_signing", boot)
        monkeypatch.setattr(
            bot,
            "_query_signature_chain",
            lambda c: {
                "device_keys": {
                    cfg.user_id: {
                        "DEV1": {
                            "keys": {"ed25519:DEV1": "k"},
                            "signatures": {cfg.user_id: {"ed25519:DEV1": "self"}},
                        }
                    }
                }
            },
        )
        monkeypatch.setattr(bot, "_wait_until_signed", _AsyncRecorder(result=True))
        monkeypatch.setattr(bot, "send_text", lambda *a: asyncio.sleep(0))
        report = asyncio.run(bot.check_command(cfg, client))
        assert boot.calls
        assert "bootstrapped" in report


# REQ-030 / TEST-013: relay CLI + hook -------------------------------------


class TestRelayCli:
    def test_on_off_status(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv("MATRIX_RELAY", "")
        marker = bot.relay_dir(tmp_path) / "abcd1234.on"
        bot.relay_mode(tmp_path, "on", session_id="abcd1234")
        assert marker.exists()
        bot.relay_mode(tmp_path, "status", session_id="abcd1234")
        out = capsys.readouterr().out
        assert "abcd1234" in out and "AN" in out
        bot.relay_mode(tmp_path, "off", session_id="abcd1234")
        assert not marker.exists()

    def test_unknown_action_exits(self, tmp_path):
        with pytest.raises(SystemExit):
            bot.relay_mode(tmp_path, "blub", session_id="x")


class TestHookPosting:
    # REQ-030: hook posts only final answers of relay-active sessions,
    # prefixed with the routing token.
    def _payload(self, **over):
        p = {
            "hook_event_name": "post_llm",
            "finish_reason": "stop",
            "response_text": "Die Antwort",
            "session_id": "0123456789abcdef",
            "turn_id": "t1",
        }
        p.update(over)
        return p

    def _run(self, tmp_path, monkeypatch, payload):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        monkeypatch.setattr(bot, "relay_active", lambda d, s: True)
        fake_client = SimpleNamespace(
            user_id=lambda: "@vibe:org",
            encryption=lambda: SimpleNamespace(
                wait_for_e2ee_initialization_tasks=_AsyncRecorder()
            ),
            get_room=lambda room_id: SimpleNamespace(),
        )
        monkeypatch.setattr(bot, "build_client", _AsyncRecorder(result=fake_client))
        monkeypatch.setattr(bot, "resolve_room_id", _AsyncRecorder(result="!room:org"))
        monkeypatch.setattr(bot, "redact_ack_for_answer", _AsyncRecorder())
        posted = []

        async def fake_send(client, room, text, chunk):
            posted.append(text)

        monkeypatch.setattr(bot, "send_text", fake_send)
        cfg = _cfg(tmp_path, instance_name="volker-arch")
        (tmp_path / "room-id.cache").write_text("!room:org\n")
        asyncio.run(bot.hook_mode(cfg))
        return posted

    def test_final_answer_posted_with_token(self, tmp_path, monkeypatch):
        posted = self._run(tmp_path, monkeypatch, self._payload())
        assert len(posted) == 1
        assert posted[0].startswith("[volker-arch s:")
        assert "Die Antwort" in posted[0]

    def test_tool_call_intermediate_not_posted(self, tmp_path, monkeypatch):
        posted = self._run(
            tmp_path, monkeypatch, self._payload(finish_reason="tool_call")
        )
        assert posted == []

    def test_empty_response_not_posted(self, tmp_path, monkeypatch):
        posted = self._run(tmp_path, monkeypatch, self._payload(response_text=""))
        assert posted == []

    def test_replay_turn_not_posted_twice(self, tmp_path, monkeypatch):
        self._run(tmp_path, monkeypatch, self._payload())
        posted = self._run(tmp_path, monkeypatch, self._payload())
        assert posted == []


# REQ-100 / TEST-020: routing state contains no message content ------------


class TestStorePermissionsRoutingState:
    def test_record_session_stores_short_id_only(self, tmp_path):
        full = "0123456789abcdef0123456789abcdef"
        short = bot.record_session(tmp_path, full)
        assert len(short) == 8
        data = (tmp_path / "sessions.json").read_text()
        assert full in data
        assert "prompt" not in data.lower()
