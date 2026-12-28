import asyncio
from types import SimpleNamespace

import pytest

from matrix_vibe_bot import (
    RoomTimelineListener,
    VerificationDelegate,
    chunk_message,
    is_allowed_sender,
    parse_command,
    pending_auto_verify,
    relay_deactivate,
    relay_on_ids,
)


class TestIsAllowedSender:
    def test_allowlist_match(self):
        assert is_allowed_sender("@a:org", "@a:org, @b:org", "@admin:org") is True

    def test_allowlist_no_match(self):
        assert is_allowed_sender("@c:org", "@a:org,@b:org", "@admin:org") is False

    def test_allowlist_empty_falls_back_to_admin(self):
        assert is_allowed_sender("@admin:org", "", "@admin:org") is True
        assert is_allowed_sender("@a:org", "", "@admin:org") is False

    def test_no_allowlist_no_admin_allows_everyone(self):
        assert is_allowed_sender("@anyone:org", "", "") is True


class TestParseCommand:
    def test_simple(self):
        assert parse_command("!vibe hello world", "!vibe") == "hello world"

    def test_no_prefix(self):
        assert parse_command("hello !vibe", "!vibe") is None

    def test_prefix_must_be_word_boundary(self):
        assert parse_command("!vibexyz foo", "!vibe") is None

    def test_empty_prompt(self):
        assert parse_command("!vibe", "!vibe") is None
        assert parse_command("!vibe   ", "!vibe") is None

    def test_multiline_prompt(self):
        assert parse_command("!vibe line1\nline2", "!vibe") == "line1\nline2"

    def test_custom_prefix(self):
        assert parse_command("vibe: go", "vibe:") == "go"


class TestParseInstanceCommand:
    def test_untagged(self):
        from matrix_vibe_bot import parse_instance_command

        assert parse_instance_command("!vibe hello", "!vibe") == ("", "hello")

    def test_tagged(self):
        from matrix_vibe_bot import parse_instance_command

        assert parse_instance_command("!vibe@volker-arch-ki hello there", "!vibe") == (
            "volker-arch-ki",
            "hello there",
        )

    def test_tagged_multiline(self):
        from matrix_vibe_bot import parse_instance_command

        assert parse_instance_command("!vibe@ki line1\nline2", "!vibe") == (
            "ki",
            "line1\nline2",
        )

    def test_tagged_empty_prompt(self):
        from matrix_vibe_bot import parse_instance_command

        assert parse_instance_command("!vibe@ki", "!vibe") == ("ki", "")

    def test_no_prefix(self):
        from matrix_vibe_bot import parse_instance_command

        assert parse_instance_command("hello !vibe@ki", "!vibe") == (None, None)

    def test_word_boundary(self):
        from matrix_vibe_bot import parse_instance_command

        assert parse_instance_command("!vibexyz@ki foo", "!vibe") == (None, None)

    def test_custom_prefix(self):
        from matrix_vibe_bot import parse_instance_command

        assert parse_instance_command("vibe:@ki go", "vibe:") == ("ki", "go")


class TestChunkMessage:
    def test_short_text_single_chunk(self):
        assert chunk_message("hello", 100) == ["hello"]

    def test_exact_limit(self):
        assert chunk_message("a" * 10, 10) == ["a" * 10]

    def test_prefers_newline(self):
        # cut happens at the last newline inside the limit window
        assert chunk_message("aaaa\nbbbb\ncccc", 10) == ["aaaa\nbbbb", "cccc"]

    def test_long_word_hard_cut(self):
        chunks = chunk_message("x" * 25, 10)
        assert chunks == ["x" * 10, "x" * 10, "x" * 5]

    def test_empty(self):
        assert chunk_message("", 10) == []

    def test_invalid_limit(self):
        with pytest.raises(ValueError):
            chunk_message("abc", 0)


class _FakeEmoji:
    def __init__(self, symbol, description):
        self._symbol = symbol
        self._description = description

    def symbol(self):
        return self._symbol

    def description(self):
        return self._description


class _FakeSasData:
    def __init__(self, emojis=None, decimals=None):
        self._emojis = emojis
        self._decimals = decimals

    def is_EMOJIS(self):
        return self._emojis is not None

    def is_DECIMALS(self):
        return self._decimals is not None

    @property
    def emojis(self):
        return self._emojis

    @property
    def values(self):
        return self._decimals


class _FakeController:
    def __init__(self):
        self.calls = []

    async def acknowledge_verification_request(self, sender, flow_id):
        self.calls.append(("ack", sender, flow_id))

    async def accept_verification_request(self):
        self.calls.append(("accept",))

    async def approve_verification(self):
        self.calls.append(("approve",))


class TestVerificationDelegate:
    def test_incoming_request_is_acknowledged_and_accepted(self):
        ctrl = _FakeController()
        delegate = VerificationDelegate(ctrl)
        details = SimpleNamespace(
            sender_profile=SimpleNamespace(user_id="@admin:org"),
            flow_id="flow-1",
            device_id="DEV",
            device_display_name=None,
            first_seen_timestamp=None,
        )

        async def run():
            delegate.did_receive_verification_request(details)
            await asyncio.sleep(0.05)  # let the spawned accept task run

        asyncio.run(run())
        assert ("ack", "@admin:org", "flow-1") in ctrl.calls
        assert ("accept",) in ctrl.calls

    def test_sas_emojis_trigger_auto_approve(self):
        ctrl = _FakeController()
        delegate = VerificationDelegate(ctrl)
        emoji = _FakeEmoji("🐶", "dog")

        async def run():
            delegate.did_receive_verification_data(_FakeSasData(emojis=[emoji]))
            await asyncio.sleep(0.05)

        asyncio.run(run())
        assert ("approve",) in ctrl.calls

    def test_sas_decimals_trigger_auto_approve(self):
        ctrl = _FakeController()
        delegate = VerificationDelegate(ctrl)

        async def run():
            delegate.did_receive_verification_data(_FakeSasData(decimals=[1, 2, 3]))
            await asyncio.sleep(0.05)

        asyncio.run(run())
        assert ("approve",) in ctrl.calls


def _fake_text_event(sender, body, own=False):
    # mirrors SDK: TimelineItemContent.MSG_LIKE.content = MsgLikeContent,
    # .kind = MsgLikeKind.MESSAGE, .content = MessageContent(body=..., msg_type=...)
    msg = SimpleNamespace(body=body, msg_type=SimpleNamespace(is_TEXT=lambda: True))
    kind = SimpleNamespace(is_MESSAGE=lambda: True, content=msg)
    msg_like = SimpleNamespace(kind=kind)
    content = SimpleNamespace(is_MSG_LIKE=lambda: True, content=msg_like)
    return SimpleNamespace(
        as_event=lambda: SimpleNamespace(is_own=own, sender=sender, content=content)
    )


class _FakeAppendDiff:
    def __init__(self, values):
        self.values = values

    def is_APPEND(self):
        return True

    def is_PUSH_BACK(self):
        return False

    def is_INSERT(self):
        return False

    def is_SET(self):
        return False

    def is_RESET(self):
        return False


class TestRoomTimelineListener:
    def test_text_message_dispatches_to_handler(self):
        seen = []

        async def handler(room_id, sender, body, event_id=None, reply_to=None):
            seen.append((room_id, sender, body, reply_to))

        listener = RoomTimelineListener("!room:org", handler)

        async def run():
            listener.on_update(
                [_FakeAppendDiff([_fake_text_event("@a:org", "!vibe hi")])]
            )
            await asyncio.sleep(0.05)

        asyncio.run(run())
        assert seen == [("!room:org", "@a:org", "!vibe hi", None)]

    def test_own_and_non_text_events_are_ignored(self):
        seen = []

        async def handler(room_id, sender, body, event_id=None, reply_to=None):
            seen.append(body)

        listener = RoomTimelineListener("!room:org", handler)
        non_text = SimpleNamespace(
            as_event=lambda: SimpleNamespace(
                is_own=False,
                sender="@a:org",
                content=SimpleNamespace(is_MSG_LIKE=lambda: False),
            )
        )

        async def run():
            listener.on_update(
                [
                    _FakeAppendDiff(
                        [
                            _fake_text_event("@bot:org", "own echo", own=True),
                            non_text,
                        ]
                    )
                ]
            )
            await asyncio.sleep(0.05)

        asyncio.run(run())
        assert seen == []


class TestPendingAutoVerify:
    def test_targets_returned_without_marker(self, tmp_path):
        assert pending_auto_verify(tmp_path, "@a:org, @b:org") == ["@a:org", "@b:org"]

    def test_marker_suppresses(self, tmp_path):
        (tmp_path / "verified").write_text("ok\n")
        assert pending_auto_verify(tmp_path, "@a:org") == []

    def test_empty_env(self, tmp_path):
        assert pending_auto_verify(tmp_path, "") == []


class TestVerificationDelegateMarker:
    def test_finish_writes_marker(self, tmp_path):
        ctrl = _FakeController()
        delegate = VerificationDelegate(ctrl, tmp_path)
        delegate.did_finish()
        assert (tmp_path / "verified").exists()


class TestDispatchEvent:
    def test_event_item_used_directly_without_as_event(self):
        # get_event_timeline_item_by_event_id returns an EventTimelineItem
        # (no as_event() wrapper) — dispatch must use it directly.
        from matrix_vibe_bot import _dispatch_event

        seen = []

        async def handler(room_id, sender, body, event_id=None, reply_to=None):
            seen.append((room_id, sender, body, event_id, reply_to))

        class FakeTimeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                return _fake_text_event("@a:org", "!vibe hi").as_event()

        cfg = SimpleNamespace(room_id="!room:org")
        asyncio.run(_dispatch_event(cfg, FakeTimeline(), handler, "$evt:org"))
        assert seen == [("!room:org", "@a:org", "!vibe hi", "$evt:org", None)]

    def test_fetch_failure_is_logged_not_raised(self):
        from matrix_vibe_bot import _dispatch_event

        class BrokenTimeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                raise RuntimeError("boom")

        cfg = SimpleNamespace(room_id="!room:org")
        # must not raise
        asyncio.run(_dispatch_event(cfg, BrokenTimeline(), None, "$evt:org"))


class TestSessionRouting:
    def test_extract_session_ref(self):
        from matrix_vibe_bot import extract_session_ref

        ref, inst, prompt = extract_session_ref("[s:bb2329e5] mach bitte das licht an")
        assert ref == "bb2329e5"
        assert inst is None
        assert prompt == "mach bitte das licht an"

    def test_extract_session_ref_absent(self):
        from matrix_vibe_bot import extract_session_ref

        ref, inst, prompt = extract_session_ref("normale nachricht ohne token")
        assert ref is None
        assert inst is None
        assert prompt == "normale nachricht ohne token"

    def test_extract_session_ref_with_instance_prefix(self):
        from matrix_vibe_bot import extract_session_ref

        ref, inst, prompt = extract_session_ref("[volker-arch-ki s:bb2329e5] licht an")
        assert ref == "bb2329e5"
        assert inst == "volker-arch-ki"
        assert prompt == "licht an"

    def test_extract_session_ref_with_instance_suffix(self):
        from matrix_vibe_bot import extract_session_ref

        ref, inst, prompt = extract_session_ref("[s:bb2329e5@volker-arch] licht an")
        assert ref == "bb2329e5"
        assert inst == "volker-arch"
        assert prompt == "licht an"

    def test_record_and_lookup(self, tmp_path):
        from matrix_vibe_bot import lookup_session, record_session, session_short

        sid = "bb2329e5-b0c2-8ca3-1906-ad3741f6b20a"
        short = record_session(tmp_path, sid)
        assert short == session_short(sid) == "bb2329e5"
        assert lookup_session(tmp_path, "bb2329e5") == sid
        assert lookup_session(tmp_path, "unbekannt") is None


class TestStatusText:
    def _cfg(self, **kw):
        # CHANGED: dict() call rewritten as literal (C408)
        base = {
            "instance_name": "volker-arch",
            "default_instance": "volker-arch",
            "user_id": "@vibe:boehme.cologne",
            "device_id": "2FGIRHIVSN",
        }
        base.update(kw)
        return SimpleNamespace(**base)

    def test_contains_instance_device_uptime_cmds(self):
        import time

        from matrix_vibe_bot import status_text

        state = {
            "started": time.time() - 3661,
            "last_sync_ok": time.time() - 5,
            "last_sync_err": None,
            "last_sync_err_text": "",
            "last_cmd": {"ts": time.time() - 60, "body": "hallo"},
            "cmds": 3,
        }
        s = status_text(self._cfg(), state)
        assert "instance=volker-arch (default)" in s
        assert "device=2FGIRHIVSN" in s
        assert "uptime=1h01m" in s
        assert "cmds=3" in s
        assert "last_cmd=" in s and "hallo" in s
        assert "sync: ok" in s

    def test_sync_error_is_shown(self):
        import time

        from matrix_vibe_bot import status_text

        state = {
            "started": time.time(),
            "last_sync_ok": time.time() - 70,
            "last_sync_err": time.time() - 10,
            "last_sync_err_text": "HTTPError: HTTP Error 502: Bad Gateway",
            "last_cmd": None,
            "cmds": 0,
        }
        s = status_text(
            self._cfg(instance_name="volker-arch-ki", default_instance="volker-arch"),
            state,
        )
        assert "instance=volker-arch-ki," in s  # not default -> no marker
        assert "(default)" not in s.split("instance=")[1].split(",")[0]
        assert "last error" in s and "502" in s

    def test_legacy_single_instance(self):
        import time

        from matrix_vibe_bot import status_text

        cfg = self._cfg(instance_name="", default_instance="")
        state = {
            "started": time.time(),
            "last_sync_ok": None,
            "last_sync_err": None,
            "last_cmd": None,
            "cmds": 0,
        }
        s = status_text(cfg, state)
        assert (
            s.startswith("[single] status:")
            and "instance=-" in s
            and "sync: ok never" in s
        )


class TestCleanupKeepRule:
    NOW = 1_800_000_000_000  # fixed epoch ms
    FRESH = 48 * 3600 * 1000
    # CHANGED: eigenes (groesseres) Fenster fuer Sibling-Bot-Devices
    BOT_FRESH = 336 * 3600 * 1000  # 14 Tage (Default MATRIX_CLEANUP_BOT_FRESH_HOURS)

    def _dev(self, did, name=None, last_seen=None):
        return {"device_id": did, "display_name": name, "last_seen_ts": last_seen}

    def test_own_device_always_kept(self):
        from matrix_vibe_bot import cleanup_keep_rule

        devs = [self._dev("OWN"), self._dev("OWN", "matrix-vibe-bot", None)]
        assert (
            cleanup_keep_rule(devs, "OWN", self.NOW, self.FRESH, self.BOT_FRESH) == []
        )

    def test_fresh_named_bot_device_of_other_instance_kept(self):
        from matrix_vibe_bot import cleanup_keep_rule

        devs = [self._dev("OTHER", "matrix-vibe-bot", self.NOW - 3600_000)]
        assert (
            cleanup_keep_rule(devs, "OWN", self.NOW, self.FRESH, self.BOT_FRESH) == []
        )

    def test_offline_sibling_bot_device_within_bot_window_kept(self):
        # CHANGED: Ki-Bot war tagelang offline (>48h) und wuerde vom alten
        # 48h-Fenster geloescht (=> ausgeloggt); das groessere Bot-Fenster
        # muss ihn behalten.
        from matrix_vibe_bot import cleanup_keep_rule

        devs = [self._dev("KI", "matrix-vibe-bot", self.NOW - 5 * 24 * 3600_000)]
        assert (
            cleanup_keep_rule(devs, "OWN", self.NOW, self.FRESH, self.BOT_FRESH) == []
        )

    def test_stale_named_bot_device_deleted(self):
        from matrix_vibe_bot import cleanup_keep_rule

        devs = [self._dev("OLD", "matrix-vibe-bot", self.NOW - self.BOT_FRESH - 1)]
        assert cleanup_keep_rule(devs, "OWN", self.NOW, self.FRESH, self.BOT_FRESH) == [
            "OLD"
        ]

    def test_unnamed_and_diag_devices_deleted(self):
        from matrix_vibe_bot import cleanup_keep_rule

        devs = [
            self._dev("ADHOC", None, self.NOW - 1000),
            self._dev("DIAG", "diag-x-123", self.NOW - 1000),
            self._dev("NONAME", None, None),
        ]
        assert cleanup_keep_rule(devs, "OWN", self.NOW, self.FRESH, self.BOT_FRESH) == [
            "ADHOC",
            "DIAG",
            "NONAME",
        ]


class TestUndecryptedWarning:
    """CHANGED: Pending-Tracking fuer unentschluesselbare Events + Warnung/
    Recovery-Meldung (Warn-Feature 2026-12-21)."""

    def _reset(self):
        import matrix_vibe_bot as m

        m._UNDECRYPTED_PENDING.clear()
        m._UNDECRYPTED_LAST_WARN = 0.0
        m._UNDECRYPTED_WAS_STUCK = False
        return m

    def _cfg(self):
        import os

        os.environ.pop("MATRIX_UNDECRYPTED_WARN_SECONDS", None)
        os.environ.pop("MATRIX_UNDECRYPTED_WARN_REPEAT_SECONDS", None)
        return SimpleNamespace(
            instance_name="volker-arch",
            allowed_senders="@foxcris:boehme.cologne",
            admin_user="",
        )

    def test_fresh_entry_warns_not(self):
        m = self._reset()
        cfg = self._cfg()
        m.undecrypted_note("E1", "@foxcris:boehme.cologne", cfg)
        t0 = m._UNDECRYPTED_PENDING["E1"]
        assert m.undecrypted_warning(cfg, now=t0 + 10) is None

    def test_old_entry_warns_with_count_and_instance(self):
        import time

        m = self._reset()
        cfg = self._cfg()
        m.undecrypted_note("E1", "@foxcris:boehme.cologne", cfg)
        m.undecrypted_note("E2", "@foxcris:boehme.cologne", cfg)
        t0 = time.time()
        warn = m.undecrypted_warning(cfg, now=t0 + 200)
        assert warn is not None
        assert "2 betroffen" in warn and "volker-arch" in warn
        assert m._UNDECRYPTED_LAST_WARN == t0 + 200

    def test_non_allowed_sender_ignored(self):
        import time

        m = self._reset()
        cfg = SimpleNamespace(
            instance_name="x", allowed_senders="@foxcris:boehme.cologne", admin_user=""
        )
        m.undecrypted_note("E1", "@stranger:boehme.cologne", cfg)
        assert m.undecrypted_warning(cfg, now=time.time() + 10_000) is None
        assert "E1" not in m._UNDECRYPTED_PENDING

    def test_repeat_window_dedupes(self):
        import time

        m = self._reset()
        cfg = self._cfg()
        t0 = time.time()
        m.undecrypted_note("E1", "@foxcris:boehme.cologne", cfg)
        assert m.undecrypted_warning(cfg, now=t0 + 200) is not None
        assert m.undecrypted_warning(cfg, now=t0 + 400) is None  # within 3600s
        assert (
            m.undecrypted_warning(cfg, now=t0 + 3801) is not None
        )  # repeat window passed

    def test_recovery_message_after_resolve(self):
        import time

        m = self._reset()
        cfg = self._cfg()
        t0 = time.time()
        m.undecrypted_note("E1", "@foxcris:boehme.cologne", cfg)
        assert m.undecrypted_warning(cfg, now=t0 + 200) is not None  # warning
        m.undecrypted_resolve("E1")
        rec = m.undecrypted_warning(cfg, now=t0 + 300)
        assert rec is not None and "funktioniert wieder" in rec
        # recovery nur einmal; danach keine Meldung mehr
        assert m.undecrypted_warning(cfg, now=t0 + 400) is None

    def test_no_recovery_without_prior_warning(self):
        import time

        m = self._reset()
        cfg = self._cfg()
        m.undecrypted_note("E1", "@foxcris:boehme.cologne", cfg)
        m.undecrypted_resolve("E1")  # resolved before the warning threshold
        assert m.undecrypted_warning(cfg, now=time.time() + 10_000) is None

    def test_eviction_swallows_recovery(self):
        # nach 6h Eviction gilt "aufgegeben" — keine Recovery-Meldung
        import time

        m = self._reset()
        cfg = self._cfg()
        t0 = time.time()
        m.undecrypted_note("E1", "@foxcris:boehme.cologne", cfg)
        assert m.undecrypted_warning(cfg, now=t0 + 200) is not None
        rec = m.undecrypted_warning(cfg, now=t0 + m.UNDECRYPTED_WARN_MAX_AGE + 10)
        assert rec is None
        assert "E1" not in m._UNDECRYPTED_PENDING

    def test_disabled_via_env(self):
        import time

        m = self._reset()
        cfg = self._cfg()
        import os

        os.environ["MATRIX_UNDECRYPTED_WARN_SECONDS"] = "0"
        try:
            m.undecrypted_note("E1", "@foxcris:boehme.cologne", cfg)
            assert m.undecrypted_warning(cfg, now=time.time() + 999_999) is None
        finally:
            os.environ.pop("MATRIX_UNDECRYPTED_WARN_SECONDS", None)


class _FakeMsg:
    def __init__(self, body, reply_to=None):
        self.body = body
        self.msg_type = SimpleNamespace(is_TEXT=lambda: True)
        self.in_reply_to = reply_to


class _FakeKind:
    def __init__(self, msg):
        self.is_MESSAGE = lambda: True
        self.content = msg


class _FakeContent:
    def __init__(self, msg):
        self.is_MSG_LIKE = lambda: True
        self.content = SimpleNamespace(kind=_FakeKind(msg))


class TestReplyRouting:
    def test_extract_reply_to_present(self):
        from matrix_vibe_bot import extract_reply_to

        ev = SimpleNamespace(
            content=_FakeContent(
                _FakeMsg("hi", SimpleNamespace(event_id="$parent:org"))
            )
        )
        assert extract_reply_to(ev) == "$parent:org"

    def test_extract_reply_to_absent(self):
        from matrix_vibe_bot import extract_reply_to

        ev = SimpleNamespace(content=_FakeContent(_FakeMsg("hi", None)))
        assert extract_reply_to(ev) is None

    def test_session_ref_from_reply(self):
        import asyncio

        from matrix_vibe_bot import session_ref_from_reply

        class FakeTimeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                assert eid == "$parent:org"
                return SimpleNamespace(
                    content=_FakeContent(_FakeMsg("[s:bb2329e5] alte antwort", None))
                )

        ref = asyncio.run(session_ref_from_reply(FakeTimeline(), "$parent:org"))
        assert ref == ("bb2329e5", None)

    def test_session_ref_from_reply_none(self):
        import asyncio

        from matrix_vibe_bot import session_ref_from_reply

        class FakeTimeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                return SimpleNamespace(
                    content=_FakeContent(_FakeMsg("keine session", None))
                )

        assert asyncio.run(session_ref_from_reply(FakeTimeline(), "$x:org")) is None

    def test_session_ref_from_reply_with_instance(self):
        import asyncio

        from matrix_vibe_bot import session_ref_from_reply

        class FakeTimeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                return SimpleNamespace(
                    content=_FakeContent(
                        _FakeMsg("[volker-arch-ki s:bb2329e5] alte antwort", None)
                    )
                )

        ref = asyncio.run(session_ref_from_reply(FakeTimeline(), "$parent:org"))
        assert ref == ("bb2329e5", "volker-arch-ki")


class TestRelaySwitch:
    def test_default_off(self, tmp_path):
        from matrix_vibe_bot import relay_active

        assert relay_active(tmp_path, "sess-1") is False

    def test_on_marker(self, tmp_path):
        from matrix_vibe_bot import relay_active, relay_dir

        relay_dir(tmp_path).mkdir(parents=True)
        (relay_dir(tmp_path) / "sess-1.on").touch()
        assert relay_active(tmp_path, "sess-1") is True
        assert relay_active(tmp_path, "sess-2") is False

    def test_env_override(self, tmp_path, monkeypatch):
        from matrix_vibe_bot import relay_active

        monkeypatch.setenv("MATRIX_RELAY", "1")
        assert relay_active(tmp_path, "egal") is True


# CHANGED: tests for the _dispatch_event retry — the raw-sync watchdog can see
# an event before the SDK timeline has applied it, so the lookup must retry.
class TestDispatchEventRetry:
    def _event(self, sender="@a:org", body="!vibe hi"):
        return SimpleNamespace(
            is_own=False,
            sender=sender,
            content=_FakeContent(_FakeMsg(body, None)),
        )

    @staticmethod
    def _no_sleep(monkeypatch):
        async def _noslp(_t):
            return None

        monkeypatch.setattr(asyncio, "sleep", _noslp)

    def test_retries_until_timeline_item_appears(self, monkeypatch):
        from matrix_vibe_bot import _dispatch_event

        self._no_sleep(monkeypatch)

        calls = {"n": 0}
        event = self._event()

        class Timeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise RuntimeError(
                        "Generic: msg='Item with given event ID not found'"
                    )
                return event

        handled = []

        async def handler(room_id, sender, body, event_id, reply_to):
            handled.append((sender, body, event_id, reply_to))

        cfg = SimpleNamespace(room_id="!room:org")
        asyncio.run(_dispatch_event(cfg, Timeline(), handler, "$e:org"))
        assert calls["n"] == 3
        assert handled == [("@a:org", "!vibe hi", "$e:org", None)]

    def test_gives_up_after_max_attempts_restarts(self, monkeypatch):
        # CHANGED: nach erschöpften Retries wird der Prozess kontrolliert
        # neu gestartet (os._exit(75)) — die Timeline ist danach praktisch
        # immer tot (Event-Cache-Korruption), ohne Restart gingen alle
        # Folgenachrichten verloren.
        import os as _os

        from matrix_vibe_bot import _dispatch_event

        self._no_sleep(monkeypatch)

        calls = {"n": 0}

        class Timeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                calls["n"] += 1
                raise RuntimeError("Generic: msg='Item with given event ID not found'")

        async def handler(*args):
            raise AssertionError("handler must not run")

        exits = []

        def fake_exit(code):
            exits.append(code)
            raise SystemExit(code)

        monkeypatch.setattr(_os, "_exit", fake_exit)

        cfg = SimpleNamespace(room_id="!room:org")
        with pytest.raises(SystemExit):
            asyncio.run(_dispatch_event(cfg, Timeline(), handler, "$e:org"))
        assert calls["n"] == 10
        assert exits == [75]

    def test_recovers_event_via_fallback_fetch(self, monkeypatch):
        # CHANGED: Fallback — Timeline tot, aber Room.load_or_fetch_event
        # liefert das Event: verarbeiten, dann Restart (exit 75).
        import os as _os

        from matrix_vibe_bot import _dispatch_event

        self._no_sleep(monkeypatch)

        class Timeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                raise RuntimeError("Generic: msg='Item with given event ID not found'")

        # TimelineEvent-aehnliches Objekt (Struktur siehe
        # _text_from_timeline_event)
        mt = SimpleNamespace(
            is_TEXT=lambda: True,
            is_NOTICE=lambda: False,
            is_EMOTE=lambda: False,
            content=SimpleNamespace(body="!vibe hi"),
        )
        ml = SimpleNamespace(
            is_ROOM_MESSAGE=lambda: True, message_type=mt, in_reply_to_event_id=None
        )
        tl_event = SimpleNamespace(
            content=SimpleNamespace(is_MESSAGE_LIKE=lambda: True, content=ml),
            sender_id="@a:org",
        )

        async def fallback_fetch(eid):
            return tl_event

        handled = []

        async def handler(room_id, sender, body, event_id, reply_to):
            handled.append((sender, body, event_id, reply_to))

        exits = []

        def fake_exit(code):
            exits.append(code)
            raise SystemExit(code)

        monkeypatch.setattr(_os, "_exit", fake_exit)

        cfg = SimpleNamespace(room_id="!room:org")
        with pytest.raises(SystemExit):
            asyncio.run(
                _dispatch_event(
                    cfg, Timeline(), handler, "$e:org", fallback_fetch=fallback_fetch
                )
            )
        assert handled == [("@a:org", "!vibe hi", "$e:org", None)]
        assert exits == [75]

    def test_other_errors_raise_immediately(self, monkeypatch):
        from matrix_vibe_bot import _dispatch_event

        calls = {"n": 0}

        class Timeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                calls["n"] += 1
                raise RuntimeError("connection reset")

        async def handler(*args):
            raise AssertionError("handler must not run")

        cfg = SimpleNamespace(room_id="!room:org")
        asyncio.run(_dispatch_event(cfg, Timeline(), handler, "$e:org"))
        assert calls["n"] == 1

    def test_success_first_try(self):
        from matrix_vibe_bot import _dispatch_event

        event = self._event()

        class Timeline:
            async def get_event_timeline_item_by_event_id(self, eid):
                return event

        handled = []

        async def handler(room_id, sender, body, event_id, reply_to):
            handled.append((sender, body))

        cfg = SimpleNamespace(room_id="!room:org")
        asyncio.run(_dispatch_event(cfg, Timeline(), handler, "$e:org"))
        assert handled == [("@a:org", "!vibe hi")]


class TestEvaluateSignatureChainSignedList:
    def test_signed_list_contains_verified_devices(self):
        from matrix_vibe_bot import _evaluate_signature_chain

        data = {
            "device_keys": {
                "@vibe:org": {
                    "DEV1": {
                        "keys": {"ed25519:DEV1": "k"},
                        "signatures": {"@vibe:org": {"ed25519:SSKKEY": "sig"}},
                    },
                    "DEV2": {
                        "keys": {"ed25519:DEV2": "k"},
                        "signatures": {"@vibe:org": {"ed25519:DEV2": "sig"}},
                    },
                }
            },
            "self_signing_keys": {"@vibe:org": {"keys": {"ed25519:SSKKEY": "key"}}},
        }
        result = _evaluate_signature_chain(data, "@vibe:org", "DEV2")
        assert result["signed"] == ["DEV1"]
        assert result["unsigned"] == ["DEV2"]
        assert result["own_signed"] is False


class TestEvaluateSignatureChain:
    """`!check` signature-chain evaluation (pure function)."""

    def _keys_query(self, ssk_id="ed25519:SSKKEY", devices=None):
        data = {"device_keys": {"@vibe:org": devices or {}}}
        if ssk_id:
            data["self_signing_keys"] = {"@vibe:org": {"keys": {ssk_id: "key"}}}
        return data

    def _device(self, device_id, signatures=None):
        keys = {"keys": {"ed25519:" + device_id: "k"}}
        if signatures:
            keys["signatures"] = {"@vibe:org": signatures}
        return keys

    def test_all_signed(self):
        from matrix_vibe_bot import _evaluate_signature_chain

        q = self._keys_query(
            devices={
                "DEV1": self._device("DEV1", {"ed25519:SSKKEY": "sig"}),
                "DEV2": self._device("DEV2", {"ed25519:SSKKEY": "sig"}),
            }
        )
        result = _evaluate_signature_chain(q, "@vibe:org", "DEV1")
        assert result["ssk"] == "ed25519:SSKKEY"
        assert result["own_signed"] is True
        assert result["unsigned"] == []

    def test_own_device_unsigned(self):
        from matrix_vibe_bot import _evaluate_signature_chain

        q = self._keys_query(
            devices={
                "DEV1": self._device("DEV1", {"ed25519:DEV1": "sig"}),
                "DEV2": self._device("DEV2", {"ed25519:SSKKEY": "sig"}),
            }
        )
        result = _evaluate_signature_chain(q, "@vibe:org", "DEV1")
        assert result["own_signed"] is False
        assert result["unsigned"] == ["DEV1"]

    def test_no_self_signing_key(self):
        from matrix_vibe_bot import _evaluate_signature_chain

        q = self._keys_query(
            ssk_id=None,
            devices={
                "DEV1": self._device("DEV1", {"ed25519:DEV1": "sig"}),
            },
        )
        result = _evaluate_signature_chain(q, "@vibe:org", "DEV1")
        assert result["ssk"] is None
        assert result["own_signed"] is False
        assert result["unsigned"] == ["DEV1"]

    def test_device_without_keys(self):
        from matrix_vibe_bot import _evaluate_signature_chain

        q = self._keys_query(devices={"DEV1": self._device("DEV1")})
        result = _evaluate_signature_chain(q, "@vibe:org", "DEV1")
        assert result["own_signed"] is False


class TestHealMissingDeviceKeysDecision:
    """Pure decision for the crypto-store self-heal."""

    def _decide(self, store, in_query, recovery_key):
        from matrix_vibe_bot import heal_missing_device_keys_decision

        return heal_missing_device_keys_decision(store, in_query, recovery_key)

    def test_heals_when_keys_missing_and_recovery_available(self):
        assert self._decide(True, False, True) is True

    def test_no_heal_without_store(self):
        # Fresh store — the SDK uploads device keys on its own.
        assert self._decide(False, False, True) is False

    def test_no_heal_when_keys_present(self):
        assert self._decide(True, True, True) is False

    def test_no_heal_without_recovery_key(self):
        # Without a recovery key the store reset would lose the identity.
        assert self._decide(True, False, False) is False


class TestOwnDeviceKeysPresent:
    """Fail-open check for the own device's server-side keys."""

    def _cfg(self):
        return SimpleNamespace(data_dir="/tmp", user_id="@vibe:org", device_id="DEV1")

    def test_present_when_listed(self, monkeypatch):
        import matrix_vibe_bot as bot

        monkeypatch.setattr(
            bot,
            "_query_signature_chain",
            lambda cfg: {
                "device_keys": {
                    "@vibe:org": {
                        "DEV1": {
                            "keys": {},
                            "signatures": {"@vibe:org": {"ed25519:S": "s"}},
                        }
                    }
                }
            },
            raising=False,
        )
        assert bot.own_device_keys_present(self._cfg()) is True

    def test_absent_when_not_listed(self, monkeypatch):
        import matrix_vibe_bot as bot

        monkeypatch.setattr(
            bot,
            "_query_signature_chain",
            lambda cfg: {"device_keys": {"@vibe:org": {}}},
            raising=False,
        )
        assert bot.own_device_keys_present(self._cfg()) is False

    def test_fails_open_on_query_error(self, monkeypatch):
        import matrix_vibe_bot as bot

        def boom(cfg):
            raise OSError("network down")

        monkeypatch.setattr(bot, "_query_signature_chain", boom, raising=False)
        assert bot.own_device_keys_present(self._cfg()) is True


class TestHealMissingDeviceKeys:
    """Store-reset self-heal (network call monkeypatched, tmp data dir)."""

    def _cfg(self, tmp_path):
        return SimpleNamespace(data_dir=tmp_path, user_id="@vibe:org", device_id="DEV1")

    def test_noop_without_store(self, tmp_path, monkeypatch):
        import matrix_vibe_bot as bot

        assert bot.heal_missing_device_keys(self._cfg(tmp_path)) is False
        assert list(tmp_path.iterdir()) == []

    def test_noop_when_keys_present(self, tmp_path, monkeypatch):
        import matrix_vibe_bot as bot

        (tmp_path / "matrix-sdk-crypto.sqlite3").write_text("x")
        monkeypatch.setattr(
            bot,
            "_query_signature_chain",
            lambda cfg: {
                "device_keys": {
                    "@vibe:org": {
                        "DEV1": {
                            "keys": {},
                            "signatures": {"@vibe:org": {"ed25519:S": "s"}},
                        }
                    }
                }
            },
            raising=False,
        )
        assert bot.heal_missing_device_keys(self._cfg(tmp_path)) is False
        assert (tmp_path / "matrix-sdk-crypto.sqlite3").exists()

    def test_resets_store_when_keys_missing(self, tmp_path, monkeypatch):
        import matrix_vibe_bot as bot

        (tmp_path / "matrix-sdk-crypto.sqlite3").write_text("x")
        (tmp_path / "matrix-sdk-crypto.sqlite3-wal").write_text("x")
        (tmp_path / "matrix-sdk-state.sqlite3").write_text("x")
        cache = tmp_path / "cache"
        cache.mkdir()
        (cache / "blob").write_text("x")
        (tmp_path / "session.json").write_text("{}")
        (tmp_path / "recovery.key").write_text("k")
        monkeypatch.setattr(
            bot,
            "_query_signature_chain",
            lambda cfg: {"device_keys": {"@vibe:org": {}}},
            raising=False,
        )
        assert bot.heal_missing_device_keys(self._cfg(tmp_path)) is True
        assert not list(tmp_path.glob("matrix-sdk-*.sqlite3*"))
        assert list(cache.iterdir()) == []
        # session.json and recovery.key are kept for the restart.
        assert (tmp_path / "session.json").exists()
        assert (tmp_path / "recovery.key").exists()


class TestCheckCommandReport:
    def test_report_contains_all_sections(self):
        from matrix_vibe_bot import check_command_report

        cfg = SimpleNamespace(data_dir=None)
        chain = {
            "ssk": "ed25519:SSK",
            "own_signed": False,
            "unsigned": ["DEV1", "DEV2"],
        }
        report = check_command_report(cfg, "ENABLED", "CREATED", "present", chain)
        assert "cross-signing identity: present" in report
        assert "recovery/SSSS: ENABLED" in report
        assert "key backup: CREATED" in report
        assert "NOT signed by self-signing key" in report
        assert "DEV2" in report

    def test_report_all_good(self):
        from matrix_vibe_bot import check_command_report

        cfg = SimpleNamespace(data_dir=None)
        chain = {"ssk": "ed25519:SSK", "own_signed": True, "unsigned": []}
        report = check_command_report(cfg, "ENABLED", "CREATED", "present", chain)
        assert "signed by self-signing key" in report


class TestRelayDeactivate:
    S1 = "aaaaaaaa-1111-2222-3333-444444444444"
    S2 = "bbbbbbbb-1111-2222-3333-444444444444"
    S3 = "cccccccc-1111-2222-3333-444444444444"

    def _mk(self, tmp_path, ids):
        rd = tmp_path / "relay"
        rd.mkdir()
        for i in ids:
            (rd / f"{i}.on").touch()
        return tmp_path

    def test_all(self, tmp_path):
        d = self._mk(tmp_path, [self.S1, self.S2, self.S3])
        assert relay_deactivate(d, "all") == sorted([self.S1, self.S2, self.S3])
        assert relay_on_ids(d) == []

    def test_prefix_match(self, tmp_path):
        d = self._mk(tmp_path, [self.S1, self.S2])
        assert relay_deactivate(d, self.S1[:8]) == [self.S1]
        assert relay_on_ids(d) == [self.S2]

    def test_no_match(self, tmp_path):
        d = self._mk(tmp_path, [self.S1])
        assert relay_deactivate(d, "deadbeef") == []
        assert relay_on_ids(d) == [self.S1]

    def test_missing_dir(self, tmp_path):
        assert relay_deactivate(tmp_path / "does-not-exist", "all") == []


class TestHelpText:
    def _cfg(self, instances=None):
        return SimpleNamespace(known_instances=instances or [])

    def test_contains_all_commands(self):
        from matrix_vibe_bot import help_text

        t = help_text(self._cfg())
        for cmd in (
            "!vibe <prompt>",
            "[s:xxxxxxxx]",
            "!vibe@<instanz>",
            "!vibe status",
            "!vibe relay session",
            "deactivate",
            "!trust",
            "!verify",
            "!check",
        ):
            assert cmd in t, cmd

    def test_lists_known_instances(self):
        from matrix_vibe_bot import help_text

        t = help_text(self._cfg(["volker-arch", "volker-arch-ki"]))
        assert "@volker-arch" in t and "@volker-arch-ki" in t

    def test_without_known_instances(self):
        from matrix_vibe_bot import help_text

        assert "nur die eigene Instanz" in help_text(self._cfg())


class TestUndecryptedPendingPersistence:
    """CHANGED: Pending-Notes ueberleben Restarts (Datei im Store).

    Deckt die Boot-Fenster-Luecke ab: Events, die waehrend eines Bot-
    Ausfalls bzw. vor einem Restart ankamen, loesen nach dem Restart
    weiterhin die Watchdog-Warnung aus.
    """

    def _cfg(self):
        return SimpleNamespace(
            instance_name="volker-arch",
            allowed_senders="@foxcris:boehme.cologne",
            admin_user="",
        )

    def _reset(self, tmp_path):
        import matrix_vibe_bot as m

        m._UNDECRYPTED_PENDING.clear()
        m._UNDECRYPTED_LAST_WARN = 0.0
        m._UNDECRYPTED_WAS_STUCK = False
        m._UNDECRYPTED_PENDING_FILE = str(tmp_path / 'undecrypted-pending.json')
        return m

    def _teardown(self, m):
        m._UNDECRYPTED_PENDING_FILE = None
        m._UNDECRYPTED_PENDING.clear()

    def test_note_persists_to_disk(self, tmp_path):
        import json

        m = self._reset(tmp_path)
        try:
            m.undecrypted_note('E1', '@foxcris:boehme.cologne', self._cfg())
            path = tmp_path / 'undecrypted-pending.json'
            assert path.exists()
            assert 'E1' in json.loads(path.read_text())
        finally:
            self._teardown(m)

    def test_load_restores_pending(self, tmp_path):
        m = self._reset(tmp_path)
        try:
            m.undecrypted_note('E1', '@foxcris:boehme.cologne', self._cfg())
            m._UNDECRYPTED_PENDING.clear()
            m._load_undecrypted_pending()
            assert 'E1' in m._UNDECRYPTED_PENDING
        finally:
            self._teardown(m)

    def test_resolve_removes_from_disk(self, tmp_path):
        import json

        m = self._reset(tmp_path)
        try:
            m.undecrypted_note('E1', '@foxcris:boehme.cologne', self._cfg())
            m.undecrypted_resolve('E1')
            path = tmp_path / 'undecrypted-pending.json'
            assert 'E1' not in json.loads(path.read_text())
        finally:
            self._teardown(m)

    def test_load_without_file_is_noop(self, tmp_path):
        m = self._reset(tmp_path)
        try:
            m._UNDECRYPTED_PENDING_FILE = None
            m._load_undecrypted_pending()  # must not raise
            m.undecrypted_note('E1', '@foxcris:boehme.cologne', self._cfg())
            assert not (tmp_path / 'undecrypted-pending.json').exists()
        finally:
            self._teardown(m)

    def test_load_with_broken_file_is_ignored(self, tmp_path):
        m = self._reset(tmp_path)
        try:
            (tmp_path / 'undecrypted-pending.json').write_text('{broken')
            m._load_undecrypted_pending()  # must not raise
            assert m._UNDECRYPTED_PENDING == {}
        finally:
            self._teardown(m)
