#!/usr/bin/env python3
"""Matrix bridge for the Vibe CLI — based on the official matrix-rust-sdk
Python bindings (pip package ``matrix-sdk-python``, UniFFI layer).

Using matrix-sdk-crypto (the same crypto stack as Element) gives us full
E2EE support out of the box: Olm/Megolm, cross-signing bootstrap
(``auto_enable_cross_signing``), interactive SAS verification
(``SessionVerificationController``), and automatic room-key requests /
one-time-key claiming. No manual to-device crypto is needed.

Two modes:

  bot   Long-running daemon. Listens in MATRIX_ROOM_ID for messages that
        start with COMMAND_PREFIX (default "!vibe"), runs
        `vibe -p <prompt>` as a subprocess and posts the answer back.
        Joins invited rooms automatically and auto-accepts/auto-confirms
        incoming SAS verifications (the human compares the emojis in
        Element — that is the MITM check).

  hook  One-shot mode for a Vibe post_agent hook. Reads the hook JSON
        payload from stdin and posts `response_text` to the room.

All configuration comes from environment variables (put them in
~/.vibe/matrix/env so bot + hooks inherit them); no secrets in this file.

Install:  pip install "matrix-sdk-python>=0.18"
"""

import argparse
import asyncio
import fcntl
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("matrix-vibe")

try:
    import matrix_sdk_python as sdk

    SDK_AVAILABLE = True
except ImportError:
    # Keep the pure helpers (parse_command, chunk_message, ...) importable and
    # testable without the SDK installed; only bot/hook mode needs it.
    sdk = None
    SDK_AVAILABLE = False


def env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        sys.stderr.write(f"missing required env var: {name}\n")
        sys.exit(2)
    return value or ""


class Config:
    def __init__(self, data_dir: Path):
        self.homeserver = env("MATRIX_HOMESERVER", required=True)
        self.user_id = env("MATRIX_USER_ID", required=True)
        self.password = env("MATRIX_PASSWORD")
        self.token = env("MATRIX_ACCESS_TOKEN")
        self.device_id = env("MATRIX_DEVICE_ID")
        self.room_id = env("MATRIX_ROOM_ID", required=True)
        self.admin_user = env("MATRIX_ADMIN_USER")  # may run !trust
        # Comma-separated Matrix user IDs allowed to run commands. If empty,
        # only the admin may run commands; if both are empty, everyone in the
        # room may (logged as a warning at startup).
        self.allowed_senders = env("MATRIX_ALLOWED_SENDERS")
        self.prefix = env("COMMAND_PREFIX", "!vibe")
        # Resolve the vibe binary to an absolute path: the systemd user
        # service has a minimal PATH that does not include ~/.local/bin.
        vibe_bin = env("VIBE_BIN", "vibe")
        if "/" not in vibe_bin:
            resolved = shutil.which(vibe_bin)
            if resolved is None:
                for candidate in (
                    Path.home() / ".local/bin" / vibe_bin,
                    Path("/usr/local/bin") / vibe_bin,
                ):
                    if candidate.exists():
                        resolved = str(candidate)
                        break
            if resolved:
                vibe_bin = resolved
            else:
                log.warning(
                    "vibe binary %r not found in PATH — commands will fail", vibe_bin
                )
        self.vibe_bin = vibe_bin
        self.vibe_agent = env("VIBE_AGENT")  # agent profile for the vibe subprocess
        self.vibe_workdir = env("VIBE_WORKDIR")  # cwd for the vibe subprocess
        # Optional, e.g. "auto-approve" — note: that lets the bot run any tool
        # call from a Matrix command without asking. Default: unset, so
        # approval-requiring tool calls are denied in `vibe -p` mode.
        self.vibe_approval_policy = env("VIBE_APPROVAL_POLICY")
        self.max_turns = int(env("VIBE_MAX_TURNS", "20"))
        self.sync_timeout_ms = int(env("MATRIX_SYNC_TIMEOUT_MS", "30000"))
        self.max_chunk = int(env("MATRIX_MAX_MESSAGE_CHARS", "60000"))
        self.vibe_timeout_s = int(env("VIBE_TIMEOUT_SECONDS", "900"))
        # Multi-instance routing: name of this instance (empty = legacy
        # single-instance mode), the default instance that handles untagged
        # commands, and the known instances (comma-separated, for error msgs).
        self.instance_name = env("MATRIX_INSTANCE_NAME")
        self.default_instance = env("MATRIX_DEFAULT_INSTANCE")
        self.known_instances = [
            x.strip() for x in env("MATRIX_INSTANCES").split(",") if x.strip()
        ]
        self.data_dir = data_dir


def parse_command(body: str, prefix: str) -> str | None:
    """Return the prompt if body is a command message, else None."""
    if not body.startswith(prefix):
        return None
    rest = body[len(prefix) :]
    if rest and rest[0] not in (" ", "\t", "\n"):
        return None  # e.g. "!vibexyz" is not our command
    prompt = rest.strip()
    return prompt or None


def parse_instance_command(body: str, prefix: str):
    """Parse ``<prefix>@<instance> <prompt>`` or plain ``<prefix> <prompt>``.

    Returns (instance_tag, prompt) — instance_tag is "" for an untagged
    command. Returns (None, None) if body is not a command message at all.
    """
    if not body.startswith(prefix):
        return None, None
    rest = body[len(prefix) :]
    if not rest:
        return None, None
    if rest[0] == "@":
        m = re.match(r"@([A-Za-z0-9_.-]+)(?:[ \t\n]+(.*))?$", rest, re.DOTALL)
        if not m:
            return None, None
        return m.group(1), (m.group(2) or "").strip()
    if rest[0] not in (" ", "\t", "\n"):
        return None, None  # e.g. "!vibexyz" is not our command
    return "", rest.strip()


# Routing token in commands and posted answers: [s:xxxxxxxx],
# [<instance> s:xxxxxxxx] (hook prefix) or [s:xxxxxxxx@<instance>].
SESSION_REF_RE = re.compile(
    r"\[(?:([A-Za-z0-9_.-]+)[ \t]+)?s:([0-9a-fA-F-]{6,40})(?:@([A-Za-z0-9_.-]+))?\]"
)


def session_short(session_id: str) -> str:
    """Short, human-typeable session prefix used in Matrix messages."""
    return (session_id or "")[:8]


def extract_session_ref(prompt: str):
    """Pull an optional routing token out of a command prompt.

    Recognises ``[s:xxxxxxxx]``, ``[<instance> s:xxxxxxxx]`` and
    ``[s:xxxxxxxx@<instance>]``. Returns (short_id_or_None, instance_or_None,
    prompt_without_token). The hook prefixes every posted answer with the
    token; a command carrying it resumes the referenced Vibe session instead
    of starting a new one.
    """
    m = SESSION_REF_RE.search(prompt)
    if not m:
        return None, None, prompt
    instance = m.group(1) or m.group(3)
    return m.group(2).lower(), instance, SESSION_REF_RE.sub("", prompt).strip()


def status_text(cfg: "Config", state: dict) -> str:
    """Status line for ``!vibe status`` — answered by EVERY instance.

    Untagged ``!vibe status`` makes each live instance report its own state;
    a missing answer from a known instance means it is down (error handling:
    one command queries all parallel instances). With a tag
    (``!vibe@<instance> status``) only that instance answers.
    """

    def ts(t):
        return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(t)) if t else "never"

    up = int(time.time() - state.get("started", time.time()))
    last_cmd = state.get("last_cmd") or {}
    sync = f"ok {ts(state.get('last_sync_ok'))}"
    if state.get("last_sync_err"):
        sync += (
            f" | last error {ts(state['last_sync_err'])}: "
            f"{str(state.get('last_sync_err_text', ''))[:80]}"
        )
    default = (
        " (default)"
        if cfg.instance_name and cfg.instance_name == cfg.default_instance
        else ""
    )
    return (
        f"[{cfg.instance_name or 'single'}] status: instance={cfg.instance_name or '-'}{default}, "
        f"user={cfg.user_id}, device={cfg.device_id or '-'}, "
        f"uptime={up // 3600}h{(up % 3600) // 60:02d}m, cmds={state.get('cmds', 0)}, "
        f"last_cmd={ts(last_cmd.get('ts'))} {last_cmd.get('body', '')!r}, sync: {sync}"
    )


def help_text(cfg: "Config") -> str:
    """Text for the ``help`` command: all room commands with a one-line
    description. Answered by the default instance (untagged) or the tagged
    one — unlike `status`, help is static, so every instance answering
    would just duplicate the text."""
    known = (
        ", ".join("@" + i for i in cfg.known_instances)
        if cfg.known_instances
        else "(nur die eigene Instanz)"
    )
    return "\n".join(
        [
            "verfügbare Befehle:",
            "  !vibe <prompt> — neue One-shot-Session, Antwort hier im Raum",
            (
                "  !vibe [s:xxxxxxxx] <prompt> — resumed die Session "
                "(Token aus einer Bot-Antwort; auch als Reply auf eine Antwort)"
            ),  # CHANGED: parenthesized implicit concat (ISC004)
            "  !vibe@<instanz> <prompt> — gezielt eine Instanz (bekannt: "
            + known
            + ")",
            "  !vibe status — Status jeder Instanz (bei ungetaggt antwortet jede)",
            "  !vibe relay session — alle Sessions mit aktivem Relay",
            (
                "  !vibe relay session deactivate <id|all> — Relay deaktivieren "
                "(Kurz-ID aus einer Bot-Antwort passt)"
            ),  # CHANGED: parenthesized implicit concat (ISC004)
            "  !trust — Verifizierungsstatus (nur Admin)",
            "  !verify — SAS-Verifizierung anstoßen (Emojis in Element)",
            "  !check — Signaturketten-Selbstprüfung (nur Admin)",
        ]
    )


def record_session(data_dir: Path, session_id: str) -> str:
    """Remember short->full session id mapping (for [s:...] routing). Returns short id."""
    short = session_short(session_id)
    if not short:
        return short
    try:
        f = data_dir / "sessions.json"
        mapping = json.loads(f.read_text()) if f.exists() else {}
        mapping[short] = session_id
        # keep the map small: most recent 100 entries
        if len(mapping) > 100:
            mapping = dict(list(mapping.items())[-100:])
        f.write_text(json.dumps(mapping))
    except Exception:
        pass
    return short


def lookup_session(data_dir: Path, short: str) -> str | None:
    """Resolve a short [s:...] id to the full session id, None if unknown."""
    try:
        f = data_dir / "sessions.json"
        if not f.exists():
            return None
        mapping = json.loads(f.read_text())
        return mapping.get(short.lower()) or mapping.get(short)
    except Exception:
        return None


def is_allowed_sender(sender: str, allowed_senders: str, admin_user: str) -> bool:
    """Decide whether a Matrix user may trigger bot commands."""
    allowed = [s.strip() for s in allowed_senders.split(",") if s.strip()]
    if allowed:
        return sender in allowed
    if admin_user:
        return sender == admin_user
    return True  # no allowlist configured at all


# CHANGED: Warnung bei unentschluesselbaren Events — der Bot sieht rohe
# verschluesselte Events im Watchdog, kann sie aber nach einem Key-Verlust
# nicht mehr dekodieren (Kommandos gehen still verloren, siehe Ausfall
# 2026-12-20/21). Pending-Tracking + sichtbare Warnung/Recovery-Meldung im
# Raum machen das sichtbar.
_UNDECRYPTED_PENDING: dict = {}  # event_id -> first seen (time.time())
_UNDECRYPTED_LAST_WARN = 0.0  # last warning posted (time.time(), 0 = none)
_UNDECRYPTED_WAS_STUCK = False  # warning posted; recovery not yet reported
# CHANGED: Pending-Notes persistent machen, damit der Watchdog nach einem
# Restart weiter warnt (Boot-Fenster-Luecke: Events, die waehrend eines
# Ausfalls ankamen, werden vom Watchdog nach Restart nicht mehr gesehen).
_UNDECRYPTED_PENDING_FILE: str | None = None  # store/undecrypted-pending.json


def _load_undecrypted_pending() -> None:
    """Restore pending undecrypted notes from disk (survives restarts)."""
    if not _UNDECRYPTED_PENDING_FILE:
        return
    try:
        with open(_UNDECRYPTED_PENDING_FILE, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            _UNDECRYPTED_PENDING.update(data)
    except (OSError, ValueError):
        log.debug('no readable undecrypted pending file')


def _save_undecrypted_pending() -> None:
    """Persist pending undecrypted notes (best effort)."""
    if not _UNDECRYPTED_PENDING_FILE:
        return
    try:
        with open(_UNDECRYPTED_PENDING_FILE, 'w', encoding='utf-8') as f:
            json.dump(_UNDECRYPTED_PENDING, f)
    except OSError:
        log.debug('could not persist undecrypted pending notes')


UNDECRYPTED_WARN_MAX_AGE = 6 * 3600  # pending entries dropped after 6h


def undecrypted_note(event_id: str, sender: str, cfg: "Config") -> None:
    """Register an encrypted event from an allowed sender seen in raw sync."""
    if not is_allowed_sender(sender, cfg.allowed_senders, cfg.admin_user):
        return
    if len(_UNDECRYPTED_PENDING) > 500:
        _UNDECRYPTED_PENDING.clear()
    _UNDECRYPTED_PENDING.setdefault(event_id, time.time())
    _save_undecrypted_pending()


def undecrypted_resolve(event_id: str) -> None:
    """Called once an event was actually decrypted (content readable)."""
    global _UNDECRYPTED_WAS_STUCK
    if (
        _UNDECRYPTED_PENDING.pop(event_id, None) is not None
        and _UNDECRYPTED_LAST_WARN > 0
    ):
        # at least one formerly warned-about event decrypted again
        _UNDECRYPTED_WAS_STUCK = True
    _save_undecrypted_pending()


def undecrypted_warning(cfg: "Config", now: float) -> str | None:
    """Warning text when undecrypted events aged past the threshold, or a
    one-time recovery text once all of them decrypted again; None otherwise.
    Pure logic (no I/O) — unit-testable; also evicts stale entries."""
    global _UNDECRYPTED_LAST_WARN, _UNDECRYPTED_WAS_STUCK
    warn_after = int(env("MATRIX_UNDECRYPTED_WARN_SECONDS", "180"))
    repeat_after = int(env("MATRIX_UNDECRYPTED_WARN_REPEAT_SECONDS", "3600"))
    if warn_after <= 0:
        return None
    evicted = 0
    for eid, ts in list(_UNDECRYPTED_PENDING.items()):
        if now - ts > UNDECRYPTED_WARN_MAX_AGE:
            _UNDECRYPTED_PENDING.pop(eid, None)
            evicted += 1
    if evicted:
        _save_undecrypted_pending()
    if not _UNDECRYPTED_PENDING:
        if _UNDECRYPTED_WAS_STUCK:
            _UNDECRYPTED_WAS_STUCK = False
            if not evicted:  # recovery only if entries resolved, not evicted
                _UNDECRYPTED_LAST_WARN = 0.0
                return (
                    f"✅ Entschlüsselung funktioniert wieder (Instanz "
                    f"{cfg.instance_name or '-'}) — Kommandos werden "
                    "wieder verarbeitet."
                )
        return None
    oldest = min(_UNDECRYPTED_PENDING.values())
    if now - oldest < warn_after:
        return None  # youngest failure is still inside the threshold
    if now - _UNDECRYPTED_LAST_WARN < repeat_after:
        return None
    _UNDECRYPTED_LAST_WARN = now
    age_min = int((now - oldest) / 60)
    return (
        f"⚠️ Ich kann seit {age_min} min keine Nachrichten in diesem "
        f"Raum entschlüsseln ({len(_UNDECRYPTED_PENDING)} betroffen, "
        f"Instanz {cfg.instance_name or '-'}). Kommandos gehen verloren — "
        "bitte Keys reparieren (z. B. zweite Bot-Instanz starten, damit "
        "der Raum-Key ins Key-Backup gelangt) und Nachricht erneut senden."
    )


def _is_decrypted(event) -> bool:
    """Best-effort check that a timeline item carries decrypted content.
    TimelineItemContent exposes is_UNABLE_TO_DECRYPT() for UTD variants
    (verified in the installed SDK bindings; getattr-guarded anyway)."""
    content = getattr(event, "content", None)
    if content is None:
        return False
    for obj in (content, getattr(content, "content", None)):
        fn = getattr(obj, "is_UNABLE_TO_DECRYPT", None)
        if callable(fn) and fn():
            return False
    return True


def pending_auto_verify(data_dir: Path, targets_env: str) -> list[str]:
    """One-shot auto verification: user IDs from MATRIX_AUTO_REQUEST_VERIFICATION,
    but only until the `verified` marker file exists in the data dir (written
    when a verification finishes). Keeps restarts from re-triggering it."""
    if (data_dir / "verified").exists():
        return []
    return [u.strip() for u in targets_env.split(",") if u.strip()]


def chunk_message(text: str, limit: int) -> list[str]:
    """Split text into chunks of at most `limit` chars, preferring line breaks."""
    if limit <= 0:
        raise ValueError("limit must be positive")
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:  # no good line break, cut at last space
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


async def maybe_await(value):
    """Await value if it is awaitable, else return it as-is."""
    if inspect.isawaitable(value):
        return await value
    return value


def spawn_from_callback(coro) -> None:
    """Schedule a coroutine from a UniFFI listener callback.

    UniFFI invokes listener delegates on a Rust callback thread, not on the
    asyncio loop, so asyncio.ensure_future() would fail there. Route through
    the main loop explicitly (thread-safe)."""
    if MAIN_LOOP is not None and MAIN_LOOP.is_running():
        asyncio.run_coroutine_threadsafe(coro, MAIN_LOOP)
    else:
        asyncio.ensure_future(coro)


_PLATFORM_INITIALIZED = False
MAIN_LOOP: asyncio.AbstractEventLoop | None = None


def init_sdk_platform() -> None:
    """One-time UniFFI/runtime setup: bind the asyncio loop and tracing."""
    global _PLATFORM_INITIALIZED, MAIN_LOOP
    if _PLATFORM_INITIALIZED or not SDK_AVAILABLE:
        return
    MAIN_LOOP = asyncio.get_event_loop()
    sdk.uniffi_set_event_loop(MAIN_LOOP)
    sdk.init_platform(
        sdk.TracingConfiguration(
            log_level=getattr(
                sdk.LogLevel, os.environ.get("MATRIX_SDK_LOG_LEVEL", "WARN")
            ),
            trace_log_packs=[],
            extra_targets=[],
            # SDK-Logs (to-device events, verification flow) ins Journal:
            write_to_stdout_or_system=os.environ.get("MATRIX_SDK_LOG_TO_STDOUT", "1")
            == "1",
            write_to_files=None,
            sentry_config=None,
        ),
        True,  # lightweight tokio runtime
    )
    _PLATFORM_INITIALIZED = True


def stable_device_id(data_dir: Path) -> str:
    """Return a stable device id for fresh logins (persisted in the data
    dir), so restarts do not create a new unverified Matrix device every
    time the session file is missing. MATRIX_DEVICE_ID overrides this."""
    import secrets

    device_file = data_dir / "device_id"
    if device_file.exists():
        value = device_file.read_text().strip()
        if value:
            return value
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    device_id = "".join(secrets.choice(alphabet) for _ in range(10))
    device_file.write_text(device_id + "\n")
    os.chmod(device_file, 0o600)
    return device_id


def _session_to_json(session) -> str:
    return json.dumps(
        {
            "access_token": session.access_token,
            "refresh_token": session.refresh_token,
            "user_id": session.user_id,
            "device_id": session.device_id,
            "homeserver_url": session.homeserver_url,
            "oauth_data": session.oauth_data,
            "sliding_sync_version": session.sliding_sync_version.name,
        }
    )


def _session_from_json(data: dict) -> "sdk.Session":
    # Sessions stored by older bot versions carry NONE; the bot uses sliding
    # sync now, so upgrade to NATIVE (the builder probed the server already).
    version = data.get("sliding_sync_version") or "NATIVE"
    if version == "NONE":
        version = "NATIVE"
    return sdk.Session(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
        user_id=data["user_id"],
        device_id=data["device_id"],
        homeserver_url=data["homeserver_url"],
        oauth_data=data.get("oauth_data"),
        sliding_sync_version=sdk.SlidingSyncVersion[version],
    )


def _token_valid(cfg: "Config", access_token: str) -> bool:
    """Cheap whoami check that a stored access token is still accepted.

    Stored sessions can go stale (token revoked server-side, no refresh
    token stored); the SDK cannot recover from that on its own. Must be
    checked *before* restore_session — a client with a restored session
    refuses to log in again ("AlreadyInitialized").

    Positive results are cached for 5 min (keyed by token hash): the hook
    runs once per answer, and with a stale AAAA record every urllib connect
    first stalls on dead IPv6 for the whole socket timeout before falling
    back to IPv4 — that made relay posts lag ~10s behind the answer.
    Negative results are not cached, so a revoked token re-logs in at once.
    """
    cache_file = cfg.data_dir / "token-valid.cache"
    fingerprint = hashlib.sha256(access_token.encode()).hexdigest()[:16]
    try:
        if cache_file.exists():
            cached_fp, _, cached_ts = cache_file.read_text().strip().partition(":")
            if cached_fp == fingerprint and time.time() - float(cached_ts) < 300:
                return True
    except Exception:
        pass
    try:
        req = urllib.request.Request(
            cfg.homeserver.rstrip("/") + "/_matrix/client/v3/account/whoami",
            headers={"Authorization": "Bearer " + access_token},
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            ok = resp.status == 200
    except Exception:
        return False
    try:
        cache_file.write_text(f"{fingerprint}:{time.time()}\n")
    except Exception:
        pass
    return ok


async def build_client(cfg: Config, data_dir: Path):
    """Build a matrix-rust-sdk client with a persistent SQLite store.

    The SQLite store keeps the crypto state (Olm/Megolm keys, cross-signing
    keys). The login session itself is persisted by us as session.json and
    restored via restore_session() (build() does not auto-restore it).
    Cross-signing is bootstrapped automatically on login.
    """
    init_sdk_platform()
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = data_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    builder = (
        sdk.ClientBuilder()
        .homeserver_url(cfg.homeserver)
        .username(cfg.user_id)
        .session_paths(str(data_dir), str(cache_dir))
        .auto_enable_cross_signing(True)
        # Sliding Sync (native) — required by client.sync_service(); the classic
        # sync_v2 + event cache drops room updates for unlinked rooms.
        .sliding_sync_version_builder(sdk.SlidingSyncVersionBuilder.DISCOVER_NATIVE)
    )
    try:
        builder = builder.cross_process_lock_config(
            sdk.CrossProcessLockConfig.MULTI_PROCESS()
        )
    except Exception:
        pass  # older SDK versions: default lock config is fine
    client = await builder.build()

    session_file = data_dir / "session.json"
    if session_file.exists():
        try:
            session_data = json.loads(session_file.read_text())
            # A restored session can be stale (token revoked server-side, no
            # refresh token): without a check the first send would fail with
            # 401 and nobody would notice (hook stderr is discarded by Vibe).
            if not cfg.password or _token_valid(cfg, session_data["access_token"]):
                await client.restore_session(_session_from_json(session_data))
                log.info(
                    "session restored from %s: user=%s device=%s",
                    session_file,
                    client.user_id(),
                    client.device_id(),
                )
                return client
            log.warning(
                "stored session token rejected by homeserver — logging in again"
            )
        except Exception as exc:
            log.warning(
                "restore_session from %s failed (%s: %s) — logging in again",
                session_file,
                type(exc).__name__,
                exc,
            )

    device_id = cfg.device_id or stable_device_id(data_dir)
    if env("MATRIX_CLEAR_CACHES") == "1":
        try:
            await client.clear_caches()
            log.info("caches cleared (MATRIX_CLEAR_CACHES=1)")
        except Exception as exc:
            log.warning("clear_caches failed: %s: %s", type(exc).__name__, exc)
    if cfg.password:
        await client.login(cfg.user_id, cfg.password, "matrix-vibe-bot", device_id)
    elif cfg.token:
        await client.restore_session(
            sdk.Session(
                access_token=cfg.token,
                refresh_token=None,
                user_id=cfg.user_id,
                device_id=device_id,
                homeserver_url=cfg.homeserver,
                oauth_data=None,
                sliding_sync_version=sdk.SlidingSyncVersion.NATIVE,
            )
        )
    else:
        sys.stderr.write("set MATRIX_PASSWORD or MATRIX_ACCESS_TOKEN\n")
        sys.exit(2)
    log.info("login ok: user=%s device=%s", client.user_id(), client.device_id())
    session_file.write_text(_session_to_json(client.session()))
    os.chmod(session_file, 0o600)
    return client


class _NoopProgress:
    def on_update(self, status) -> None:
        pass


async def ensure_recovery(client, data_dir: Path) -> None:
    """Make cross-signing complete: enable SSSS recovery + key backup once.

    The SessionVerificationController silently drops incoming verification
    requests from other users while our own cross-signing status is not
    "complete" — enable_recovery() fixes exactly that (stores the cross-signing
    private keys in secret storage). Passphrase + recovery key are kept in the
    data dir (0600)."""
    enc = client.encryption()
    try:
        state = enc.recovery_state()
    except Exception:
        state = None
    if state is not None and getattr(state, "name", "") == "ENABLED":
        return
    # CHANGED: Zuerst die server-seitige Identity mit dem gespeicherten
    # Recovery-Key adoptieren (Element-Web-Recovery-Flow: Key eingeben statt
    # neue Identity erstellen). Nur wenn das fehlschlaegt, wird unten eine
    # neue Identity erstellt — sonst wurden die privaten Cross-Signing-Keys
    # verworfen ("Removed ... differs") und das Device blieb unverifiziert.
    rk_file = data_dir / "recovery.key"
    if rk_file.exists():
        stored = rk_file.read_text().strip()
        if stored:
            try:
                await enc.recover(stored)
                log.info(
                    "recovery: SSSS secrets imported with the stored "
                    "recovery key (server-side identity adopted)"
                )
                return
            except Exception as exc:
                log.warning(
                    "recover with stored recovery key failed "
                    "(%s: %s) — falling back to enable_recovery",
                    type(exc).__name__,
                    exc,
                )
    passphrase_file = data_dir / "recovery.passphrase"
    if passphrase_file.exists():
        passphrase = passphrase_file.read_text().strip()
    else:
        import secrets

        passphrase = secrets.token_urlsafe(24)
        passphrase_file.write_text(passphrase + "\n")
        os.chmod(passphrase_file, 0o600)
    try:
        try:
            key = await enc.enable_recovery(True, passphrase, _NoopProgress())
        except Exception as exc:
            # e.g. BackupExistsOnServer from an older store generation: reset
            # the server-side recovery/backup to our current cross-signing keys.
            log.warning(
                "enable_recovery failed (%s: %s) — resetting recovery key",
                type(exc).__name__,
                exc,
            )
            key = await enc.reset_recovery_key()
            await enc.enable_backups()
        key_file = data_dir / "recovery.key"
        key_file.write_text(key + "\n")
        os.chmod(key_file, 0o600)
        log.info(
            "recovery/SSSS enabled (cross-signing complete); recovery key in %s",
            key_file,
        )
    except Exception as exc:
        # Never crash the bot over recovery setup — verification requests from
        # other users may then be dropped by the SDK, but the bot stays up.
        log.error("ensure_recovery failed: %s: %s", type(exc).__name__, exc)


async def ensure_cross_signing(client, cfg: "Config") -> None:
    """Make sure the account has a real cross-signing identity (master key).

    The SessionVerificationController drops incoming verification requests
    from other users while cross_signing_status is incomplete (has_master:
    false). auto_enable_cross_signing only creates a stub if recovery/SSSS was
    not available at login; reset_identity() then creates and uploads the real
    master/self-signing/user-signing keys (password UIA)."""
    enc = client.encryption()
    try:
        ident = await enc.user_identity(cfg.user_id, True)
    except Exception:
        ident = None
    if ident is not None:
        return  # master key already present
    if not cfg.password:
        log.warning(
            "no cross-signing master key and no MATRIX_PASSWORD — "
            "cannot bootstrap cross-signing; verification requests "
            "from other users will be dropped"
        )
        return
    try:
        handle = await enc.reset_identity()
        try:
            # auth optional in 0.18.0: ohne explizite AuthData versucht die SDK,
            # die UIA-Session des Handles zu verwenden
            await handle.reset(None)
        except Exception:
            # Fallback: Passwort-UIA mit voller MXID (UserId::parse braucht Sigil)
            uid = cfg.user_id
            if not uid.startswith("@"):
                server = cfg.homeserver.split("://")[-1].split("/")[0]
                uid = f"@{uid}:{server}"
            auth = sdk.AuthData.PASSWORD(
                sdk.AuthDataPasswordDetails(identifier=uid, password=cfg.password)
            )
            await handle.reset(auth)
        log.info("cross-signing identity bootstrapped (master/self/user keys uploaded)")
    except Exception as exc:
        log.error("cross-signing bootstrap failed: %s: %s", type(exc).__name__, exc)


async def resolve_room_id(client, room: str) -> str:
    """Resolve a room alias (#room:server) to its internal id (!...:server)."""
    if room.startswith("#"):
        resolved = await client.resolve_room_alias(room)
        if resolved is None or not resolved.room_id:
            raise RuntimeError(f"cannot resolve room alias {room}")
        log.info("room alias %s resolves to %s", room, resolved.room_id)
        return resolved.room_id
    return room


async def send_text(client, room_id: str, text: str, max_chunk: int) -> list:
    """Send text to a room (markdown), chunked. In encrypted rooms the SDK
    encrypts transparently; on failure we log the full error — we never fall
    back to plaintext in an E2EE room.

    Timeline.send only QUEUES the event (RoomSendQueueUpdate::NewLocalEvent);
    the actual PUT runs in a background task. A one-shot hook process used to
    exit right after queueing, so the send raced process exit and messages
    were silently lost. Wait until every queued chunk reached a terminal
    state (SentEvent / SendError / ...) before returning.

    CHANGED: returns the list of sent event ids (one per chunk), so callers
    can reference them (z. B. Ack-Redaction); leer bei Fehlern."""
    room = client.get_room(room_id)
    if room is None:
        log.error("send to %s failed: room not in store (not joined?)", room_id)
        return []
    sent_event_ids: list = []
    timeline = await room.timeline()
    updates: list = []

    class _QueueListener:
        def on_update(self, update) -> None:
            updates.append(update)

    queue_sub = await room.subscribe_to_send_queue_updates(_QueueListener())
    try:
        for chunk in chunk_message(text, max_chunk):
            try:
                await timeline.send(sdk.message_event_content_from_markdown(chunk))
            except Exception as exc:
                log.error("send to %s failed: %s: %s", room_id, type(exc).__name__, exc)
                return sent_event_ids
        q = sdk.RoomSendQueueUpdate
        terminal_types = (
            q.SENT_EVENT,
            q.SEND_ERROR,
            q.CANCELLED_LOCAL_EVENT,
            q.REPLACED_LOCAL_EVENT,
        )
        loop = asyncio.get_event_loop()
        deadline = loop.time() + 90
        while loop.time() < deadline:
            new = [u for u in updates if isinstance(u, q.NEW_LOCAL_EVENT)]
            done = [u for u in updates if isinstance(u, terminal_types)]
            for u in done:
                # CHANGED: Event-Ids erfolgreich gesendeter Chunks einsammeln
                if isinstance(u, q.SENT_EVENT):
                    sent_event_ids.append(u.event_id)
                elif isinstance(u, q.SEND_ERROR):
                    log.error(
                        "send to %s failed: %s (recoverable=%s)",
                        room_id,
                        u.error,
                        u.is_recoverable,
                    )
            if new and len(done) >= len(new):
                return sent_event_ids
            await asyncio.sleep(0.2)
        log.warning(
            "send to %s: queue did not drain within 90s (%d/%d terminal)",
            room_id,
            len(done),
            len(new),
        )
        return sent_event_ids
    finally:
        abort = getattr(queue_sub, "abort", None)
        if abort is not None:
            try:
                abort()
            except Exception:
                pass


# CHANGED: "..."-Ack-Verwaltung. Der Bot merkt sich die Event-Id jedes
# Acks (store/ack-pending.json, pro Instanz); der Hook redactet den Ack,
# sobald die echte Antwort gepostet ist. Acks ohne Antwort raeumt der Bot
# nach ACK_TTL selbst auf (sonst bleibt ein "..." fuer immer stehen).
ACK_PENDING_FILE = "ack-pending.json"
ACK_TTL = 900  # 15 min


def _load_ack_pending(data_dir):
    try:
        v = json.loads((data_dir / ACK_PENDING_FILE).read_text())
        return v if isinstance(v, list) else []
    except Exception:
        return []


def _save_ack_pending(data_dir, entries):
    try:
        (data_dir / ACK_PENDING_FILE).write_text(json.dumps(entries))
    except Exception as exc:
        log.warning(
            "could not write %s: %s: %s", ACK_PENDING_FILE, type(exc).__name__, exc
        )


def record_ack_pending(cfg, event_id: str, session_short: str) -> None:
    entries = [
        e
        for e in _load_ack_pending(cfg.data_dir)
        if isinstance(e, dict) and time.time() - e.get("ts", 0) < ACK_TTL
    ]
    entries.append(
        {"event_id": event_id, "ts": time.time(), "session": session_short or ""}
    )
    _save_ack_pending(cfg.data_dir, entries)


def claim_pending_ack(cfg, session_short: str):
    """Ack-Event-Id fuer diese Antwort holen (und aus der Pending-Liste
    entfernen): erst exakt per Session-Kuerzel, sonst der einzige
    noch offene Ack (Single-User-Fall)."""
    entries = [e for e in _load_ack_pending(cfg.data_dir) if isinstance(e, dict)]
    now = time.time()
    recent = [e for e in entries if now - e.get("ts", 0) < ACK_TTL]
    chosen = None
    if session_short:
        for e in recent:
            if e.get("session") == session_short:
                chosen = e
                break
    if chosen is None and len(recent) == 1:
        chosen = recent[0]
    if chosen is None:
        return None
    _save_ack_pending(cfg.data_dir, [e for e in entries if e is not chosen])
    return chosen.get("event_id")


async def cleanup_stale_acks(cfg, client) -> None:
    """Verwaiste Acks (Antwort kam nie) nach ACK_TTL redacten."""
    entries = [e for e in _load_ack_pending(cfg.data_dir) if isinstance(e, dict)]
    now = time.time()
    stale = [e for e in entries if now - e.get("ts", 0) >= ACK_TTL]
    if not stale:
        return
    _save_ack_pending(cfg.data_dir, [e for e in entries if e not in stale])
    room = client.get_room(cfg.room_id)
    for e in stale:
        try:
            if room is not None:
                await room.redact(e.get("event_id"), "stale ack (no answer arrived)")
                log.info("stale ack %s redacted", e.get("event_id"))
        except Exception as exc:
            log.warning(
                "could not redact stale ack %s: %s: %s",
                e.get("event_id"),
                type(exc).__name__,
                exc,
            )


async def redact_ack_for_answer(cfg, client, session_short: str) -> None:
    """Den "..."-Ack zur finalen Antwort entfernen (best effort)."""
    try:
        ack_event_id = claim_pending_ack(cfg, session_short)
        if not ack_event_id:
            return
        room = client.get_room(cfg.room_id)
        if room is None:
            log.warning("ack redaction: room not in store — ack %s stays", ack_event_id)
            return
        await room.redact(ack_event_id, "replaced by final answer")
        log.info("ack %s redacted (answer posted)", ack_event_id)
    except Exception as exc:
        log.warning("ack redaction failed: %s: %s", type(exc).__name__, exc)


async def run_vibe(cfg: Config, prompt: str, resume_session: str | None = None) -> str:
    args = [cfg.vibe_bin]
    if resume_session:
        args += ["--resume", resume_session]
    args += ["-p", prompt, "--max-turns", str(cfg.max_turns)]
    if cfg.vibe_agent:
        args += ["--agent", cfg.vibe_agent]
    if cfg.vibe_approval_policy:
        args += ["--approval-policy", cfg.vibe_approval_policy]
    try:
        proc_env = dict(os.environ)
        # Bot-spawned runs always relay their answer to the room (the user
        # explicitly asked via !vibe), regardless of the per-session switch.
        proc_env["MATRIX_RELAY"] = "1"
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=cfg.vibe_workdir or None,
            env=proc_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        return (
            f"[vibe binary not found: {cfg.vibe_bin} — "
            "set VIBE_BIN to the absolute path]"
        )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=cfg.vibe_timeout_s)
    except TimeoutError:
        proc.kill()
        return f"[vibe timed out after {cfg.vibe_timeout_s}s]"
    text = out.decode(errors="replace").strip()
    if proc.returncode != 0:
        text = f"[vibe exited with rc={proc.returncode}]\n{text}"
    return text or "[vibe produced no output]"


async def log_fingerprint(client) -> None:
    """Log our own device keys so they can be compared in Element."""
    try:
        enc = client.encryption()
        ed25519 = await maybe_await(enc.ed25519_key())
        curve25519 = await maybe_await(enc.curve25519_key())
        log.info(
            "bot device_id=%s ed25519=%s curve25519=%s",
            client.device_id(),
            ed25519,
            curve25519,
        )
    except Exception:
        log.info("bot device_id=%s", client.device_id())


async def verification_status_text(client, user_id: str) -> str:
    """Human-readable cross-signing/verification status for a user."""
    try:
        enc = client.encryption()
        state = enc.verification_state()
        identity = await enc.user_identity(user_id, True)
        if identity is None:
            who = "no cross-signing identity (yet)"
        else:
            who = "verified" if identity.is_verified() else "NOT verified"
        return f"own verification state: {state.name}; {user_id}: {who}"
    except Exception as exc:
        return f"verification status unavailable: {type(exc).__name__}: {exc}"


def _query_signature_chain(cfg: "Config") -> dict:
    """Fetch the cross-signing signature state of the bot account via the
    plain keys/query API (same pattern as _cleanup_devices). Blocking."""
    session_file = cfg.data_dir / "session.json"
    token = json.loads(session_file.read_text())["access_token"]
    req = urllib.request.Request(
        cfg.homeserver.rstrip("/") + "/_matrix/client/v3/keys/query",
        method="POST",
        data=json.dumps({"device_keys": {cfg.user_id: []}}).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _evaluate_signature_chain(keys_query: dict, user_id: str, own_device: str) -> dict:
    """Pure evaluation of a keys/query result: is each device of the account
    signed by the account's current self-signing key?

    A device that is NOT self-signed shows the red "unverified" warning in
    Element and is excluded from trusted key flows. Returns a dict with
    ssk (current self-signing key id or None), own_signed (bool or None when
    own device unknown), and unsigned (device ids missing the signature).
    """
    ssk_id = None
    ssk = (keys_query.get("self_signing_keys") or {}).get(user_id) or {}
    for key_id in ssk.get("keys") or {}:
        if key_id.startswith("ed25519:"):
            ssk_id = key_id
            break
    unsigned = []
    signed = []
    own_signed = None
    for device_id, keys in sorted(
        (keys_query.get("device_keys") or {}).get(user_id, {}).items()
    ):
        sigs = (keys.get("signatures") or {}).get(user_id, {}) or {}
        signed_key = ssk_id is not None and ssk_id in sigs
        if device_id == own_device:
            own_signed = signed_key
        (signed if signed_key else unsigned).append(device_id)
    return {
        "ssk": ssk_id,
        "own_signed": own_signed,
        "unsigned": unsigned,
        "signed": signed,
    }


def heal_missing_device_keys_decision(
    store_exists: bool, own_device_in_keys_query: bool, recovery_key_exists: bool
) -> bool:
    """Pure decision: reset the local crypto store so the SDK re-uploads
    device keys? Only when a store exists (a fresh store uploads on its
    own), the server has no device keys for the own device, and a recovery
    key is available to re-adopt the cross-signing identity afterwards."""
    return store_exists and not own_device_in_keys_query and recovery_key_exists


def own_device_keys_present(cfg: "Config") -> bool:
    """True when the server currently lists device keys for the own device.

    Fails open (True) on query errors — a flaky network must not trigger
    a crypto-store reset."""
    try:
        chain = _evaluate_signature_chain(
            _query_signature_chain(cfg), cfg.user_id, cfg.device_id or ""
        )
    except Exception as exc:
        log.warning("device-keys check failed: %s: %s", type(exc).__name__, exc)
        return True
    return chain["own_signed"] is not None


def heal_missing_device_keys(cfg: "Config") -> bool:
    """Self-heal missing server-side device keys by resetting the local
    crypto store and exiting for a systemd restart (Restart=always).

    The SDK uploads device keys only once per store: when they disappear
    server-side, the store still believes they are uploaded and never
    re-uploads — senders cannot establish Olm sessions to the bot and
    Element shows the device as deleted. A fresh crypto store re-uploads
    the keys; ensure_recovery() re-adopts the identity via the stored
    recovery key, the SDK signs the own device, and room keys are pulled
    from the server-side key backup. Blocking. Returns True when a reset
    was performed."""
    store = cfg.data_dir / "matrix-sdk-crypto.sqlite3"
    if not store.exists():
        return False
    if own_device_keys_present(cfg):
        return False
    if not heal_missing_device_keys_decision(
        store.exists(), False, (cfg.data_dir / "recovery.key").exists()
    ):
        return False
    removed = []
    for pattern in ("matrix-sdk-crypto.sqlite3*", "matrix-sdk-state.sqlite3*"):
        for f in cfg.data_dir.glob(pattern):
            f.unlink()
            removed.append(f.name)
    cache_dir = cfg.data_dir / "cache"
    if cache_dir.exists():
        for f in cache_dir.iterdir():
            try:
                shutil.rmtree(f) if f.is_dir() else f.unlink()
            except Exception:
                pass
    log.critical(
        "server has no device keys for own device %s — reset "
        "crypto store (%s) and exiting for restart; session.json "
        "and recovery.key are kept",
        cfg.device_id,
        ", ".join(removed) or "nothing",
    )
    return True


def check_command_report(
    cfg: "Config", recovery: str, backup: str, identity: str, chain: dict
) -> str:
    """Human-readable `!check` report (pure, testable)."""
    own_device = cfg.data_dir and (cfg.data_dir / "device_id").read_text().strip()
    lines = [
        f"check: own device {own_device or '?'}",
    ]
    lines.append(f"  cross-signing identity: {identity}")
    lines.append(f"  recovery/SSSS: {recovery}")
    lines.append(f"  key backup: {backup}")
    lines.append(
        f"  signature chain: self-signing key {'present' if chain['ssk'] else 'MISSING'}"
    )
    if chain["own_signed"] is None:
        lines.append("  own device: NOT in keys/query (no uploaded keys!)")
    elif chain["own_signed"]:
        lines.append("  own device: signed by self-signing key — verified")
    else:
        lines.append(
            "  own device: NOT signed by self-signing key — "
            "shows as unverified in Element"
        )
    for device_id in chain["unsigned"]:
        marker = " (this instance)" if device_id == own_device else ""
        lines.append(f"  unsigned device: {device_id}{marker}")
    return "\n".join(lines)


async def _remove_stale_room_key_backup(cfg: "Config") -> bool:
    """Delete the server-side room-key backup (belonging to an older store
    generation whose key is not known anymore) so a fresh backup can be
    created. Returns True if no backup remains on the server."""
    session_file = cfg.data_dir / "session.json"
    token = json.loads(session_file.read_text())["access_token"]
    base = cfg.homeserver.rstrip("/")

    def call(method: str, path: str):
        req = urllib.request.Request(
            base + path,
            method=method,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    try:
        current = call("GET", "/_matrix/client/v3/room_keys/version")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return True  # no backup on the server — nothing to remove
        raise
    version = current.get("version")
    if not version:
        return False
    call("DELETE", "/_matrix/client/v3/room_keys/version/" + version)
    return True


async def _heal_recovery(cfg: "Config", enc, actions: list) -> None:
    """Self-healing for recovery/SSSS != ENABLED.

    Ladder: try the stored recovery key first (imports the SSSS secrets);
    if it is rejected (older SSSS generation), rotate the recovery key,
    delete the stale server-side room-key backup that blocks enable_backups,
    and enable a fresh one. The new recovery key is persisted to
    store/recovery.key (0600) BEFORE anything else touches the backup."""
    rk_file = cfg.data_dir / "recovery.key"
    try:
        stored = rk_file.read_text().strip()
    except Exception:
        stored = ""
    if stored:
        try:
            await enc.recover(stored)
            actions.append(
                "recovery: SSSS secrets imported with the stored recovery key"
            )
            return
        except Exception as exc:
            actions.append(
                f"recovery: stored recovery key rejected "
                f"({type(exc).__name__}) — rotating recovery key"
            )
    new_key = await enc.reset_recovery_key()
    # Persist the new key FIRST — losing it would make the SSSS unreadable.
    rk_file.write_text(new_key + "\n")
    os.chmod(rk_file, 0o600)
    actions.append(f"recovery: recovery key rotated, new key stored in {rk_file}")
    try:
        await enc.enable_backups()
    except Exception as exc:
        log.warning(
            "enable_backups failed (%s: %s) — removing stale "
            "server-side room-key backup and retrying",
            type(exc).__name__,
            exc,
        )
        removed = await _remove_stale_room_key_backup(cfg)
        if not removed:
            raise
        await enc.enable_backups()
    actions.append("recovery: room-key backup enabled")


async def check_command(cfg: "Config", client) -> str:
    """Self-check of the verification/signature chain, triggered by `!check`.

    Reports cross-signing identity, recovery/SSSS and key-backup state plus
    which devices of the bot account are signed by the account's
    self-signing key. Repair paths for an unsigned own device: a signed
    sibling device signs it via self-verification (its SSK), or — if no
    signed sibling exists — reset_identity() creates a fresh cross-signing
    identity and signs the own device."""
    enc = client.encryption()
    # Own device id: env (stable) wins; fallback to the stored file.
    own_device = cfg.device_id
    if not own_device:
        device_file = cfg.data_dir / "device_id"
        own_device = device_file.read_text().strip() if device_file.exists() else ""
    # 1. SDK-side state (non-fatal if any part is unavailable).
    identity = "unknown"
    try:
        ident = await enc.user_identity(cfg.user_id, True)
        identity = "present" if ident is not None else "MISSING (no master key)"
    except Exception as exc:
        identity = f"unavailable ({type(exc).__name__})"
    recovery = "unknown"
    try:
        recovery = enc.recovery_state().name
    except Exception as exc:
        recovery = f"unavailable ({type(exc).__name__})"
    backup = "unknown"
    try:
        backup = enc.backup_state().name
    except Exception as exc:
        backup = f"unavailable ({type(exc).__name__})"
    # 2. Signature chain via plain API.
    try:
        chain = _evaluate_signature_chain(
            await asyncio.to_thread(_query_signature_chain, cfg),
            cfg.user_id,
            own_device,
        )
    except Exception as exc:
        chain = {
            "ssk": None,
            "own_signed": None,
            "unsigned": [f"<keys/query failed: {type(exc).__name__}>"],
        }
    report = check_command_report(cfg, recovery, backup, identity, chain)
    # 3. Remediation.
    actions = []
    if identity.startswith("MISSING"):
        try:
            await ensure_cross_signing(client, cfg)
            actions.append("cross-signing identity bootstrapped")
        except Exception as exc:
            actions.append(
                f"cross-signing bootstrap FAILED: {type(exc).__name__}: {exc}"
            )
    if recovery in ("UNKNOWN", "INCOMPLETE"):
        try:
            await ensure_recovery(client, cfg.data_dir)
            actions.append("recovery/SSSS enabled via ensure_recovery()")
        except Exception as exc:
            actions.append(f"recovery setup FAILED: {type(exc).__name__}: {exc}")
        # Self-healing for a persistently INCOMPLETE state: the local store
        # is missing cross-signing secrets. Import them from SSSS with the
        # stored recovery key, then enable the room-key backup.
        try:
            await _heal_recovery(cfg, enc, actions)
        except Exception as exc:
            actions.append(f"self-healing FAILED: {type(exc).__name__}: {exc}")
    if chain["own_signed"] is None:
        # Own device has NO uploaded device keys server-side — the SDK never
        # re-uploads from a stale store (heal via store reset + restart).
        healed = False
        try:
            healed = await asyncio.to_thread(heal_missing_device_keys, cfg)
        except Exception as exc:
            actions.append(f"device-keys heal FAILED: {type(exc).__name__}: {exc}")
        if healed:
            try:
                await send_text(
                    client,
                    cfg.room_id,
                    report + "\n  self-healing: crypto store reset — restarting",
                    cfg.max_chunk,
                )
            except Exception:
                pass
            os._exit(76)
    if chain["own_signed"] is False:
        # A SAS verification against the ADMIN verifies user<->user only.
        # A device signature must come from the account's self-signing key:
        #   a) a signed sibling device can sign us via self-verification,
        #   b) without one, reset the identity from this store (fresh keys;
        #      the new SSK signs our own device).
        signed_siblings = [d for d in chain["signed"] if d != own_device]
        if signed_siblings:
            actions.append(
                "own device unsigned — requesting self-"
                "verification from signed sibling device(s) "
                + ", ".join(signed_siblings)
            )
            try:
                controller = await client.get_session_verification_controller()
                await controller.request_user_verification(cfg.user_id)
                # After "ready" the SAS must be started explicitly by the
                # requester — the SDK does not auto-start it. Retry a few
                # times until the peer has accepted ("ready" received).
                for _ in range(5):
                    await asyncio.sleep(3)
                    try:
                        await controller.start_sas_verification()
                        break
                    except Exception:
                        continue
                signed_now = await _wait_until_signed(cfg, own_device, 60)
                actions.append(
                    f"own device {own_device}: "
                    + (
                        "signed by the self-signing key"
                        if signed_now
                        else "still unsigned after 60s — check "
                        "the sibling instance's logs"
                    )
                )
            except Exception as exc:
                actions.append(f"self-verification FAILED: {type(exc).__name__}: {exc}")
        else:
            actions.append(
                "own device unsigned and no signed sibling "
                "device — resetting the cross-signing identity "
                "from this store (fresh keys; the new SSK signs "
                "our own device)"
            )
            try:
                await enc.reset_identity()
                signed_now = await _wait_until_signed(cfg, own_device, 60)
                actions.append(
                    f"identity reset: own device {own_device}: "
                    + (
                        "signed by the new self-signing key"
                        if signed_now
                        else "still unsigned after 60s — manual check needed"
                    )
                )
            except Exception as exc:
                actions.append(f"reset_identity FAILED: {type(exc).__name__}: {exc}")
    elif chain["unsigned"]:
        # Own device is signed — we may hold the private SSK and can sign
        # the remaining unsigned devices of the account via self-verification.
        remaining = [
            d for d in chain["unsigned"] if d != own_device and not d.startswith("<")
        ]
        if remaining:
            actions.append(
                "own device signed — signing remaining unsigned "
                "device(s) " + ", ".join(remaining)
            )
            try:
                controller = await client.get_session_verification_controller()
                await controller.request_user_verification(cfg.user_id)
                for dev in remaining:
                    ok = await _wait_until_signed(cfg, dev, 60)
                    actions.append(
                        f"device {dev}: "
                        + (
                            "now signed by the self-signing key"
                            if ok
                            else "still unsigned after 60s — rerun "
                            "!check on that instance"
                        )
                    )
            except Exception as exc:
                actions.append(f"self-verification FAILED: {type(exc).__name__}: {exc}")
    if actions:
        report += "\nactions:\n  - " + "\n  - ".join(actions)
    else:
        report += "\nall good — no action needed"
    log.info("!check: %s", report.replace("\n", " | "))
    return report


async def _wait_until_signed(
    cfg: "Config", device_id: str, timeout_s: int = 60
) -> bool:
    """Poll keys/query until the given device is signed by the self-signing
    key (used after a self-verification between the bot devices)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            chain = _evaluate_signature_chain(
                await asyncio.to_thread(_query_signature_chain, cfg),
                cfg.user_id,
                device_id,
            )
            if device_id not in chain["unsigned"]:
                return True
        except Exception:
            pass
        await asyncio.sleep(2)
    return False


class VerificationDelegate:
    """SessionVerificationControllerDelegate: auto-handle incoming SAS/user
    verifications. Element's "Nutzer verifizieren" sends an encrypted
    m.key.verification.request; we acknowledge + accept it, then auto-confirm
    the SAS emojis/decimals. The human compares the emoji in their own client
    with what we log here — that comparison is the MITM protection."""

    def __init__(self, controller, data_dir: Path | None = None):
        self.controller = controller
        self.data_dir = data_dir
        self._active_flow: str | None = None

    def _spawn(self, coro):
        spawn_from_callback(coro)

    def _guard(self, fn, *args):
        """Never let an exception escape into the UniFFI callback (it would
        be swallowed silently by the SDK)."""
        try:
            fn(*args)
        except Exception:
            log.exception("verification delegate callback failed")

    def did_receive_verification_request(self, details) -> None:
        self._guard(self._on_request, details)

    def _on_request(self, details) -> None:
        sender = getattr(getattr(details, "sender_profile", None), "user_id", "?")
        if self._active_flow is not None:
            # Only one SAS flow at a time — parallel requests from several of
            # the user's devices would replace each other and end in cancels.
            log.info(
                "verification request from %s device=%s flow=%s — ignored, "
                "flow %s already active",
                sender,
                details.device_id,
                details.flow_id,
                self._active_flow,
            )
            return
        self._active_flow = details.flow_id
        log.info(
            "verification request from %s device=%s flow=%s — accepting",
            sender,
            details.device_id,
            details.flow_id,
        )
        self._spawn(self._accept(sender, details.flow_id))

    async def _accept(self, sender: str, flow_id: str) -> None:
        try:
            await self.controller.acknowledge_verification_request(sender, flow_id)
            await self.controller.accept_verification_request()
        except Exception as exc:
            log.error(
                "accepting verification request failed: %s: %s", type(exc).__name__, exc
            )

    def did_accept_verification_request(self) -> None:
        self._guard(log.info, "verification request accepted by both sides")

    def did_start_sas_verification(self) -> None:
        self._guard(log.info, "SAS verification started")

    def did_receive_verification_data(self, data) -> None:
        self._guard(self._on_sas_data, data)

    def _on_sas_data(self, data) -> None:
        if data.is_EMOJIS():
            emojis = [(e.symbol(), e.description()) for e in data.emojis]
            log.info("SAS emojis (compare in Element!): %s", emojis)
        elif data.is_DECIMALS():
            log.info("SAS decimals (compare in Element!): %s", list(data.values))
        # Auto-confirm our side; the human confirms in Element after comparing.
        self._spawn(self._approve())

    async def _approve(self) -> None:
        try:
            await self.controller.approve_verification()
            log.info("SAS confirmed on bot side")
        except Exception as exc:
            log.error("approve_verification failed: %s: %s", type(exc).__name__, exc)

    def did_finish(self) -> None:
        self._guard(self._on_finish)

    def _on_finish(self) -> None:
        self._active_flow = None
        log.info("verification finished — trust established")
        if self.data_dir is not None:
            try:
                (self.data_dir / "verified").write_text("ok\n")
            except Exception:
                log.exception("could not write verified marker")

    def did_cancel(self) -> None:
        self._guard(self._on_cancel)

    def _on_cancel(self) -> None:
        self._active_flow = None
        log.warning("verification cancelled by the other side")

    def did_fail(self) -> None:
        self._guard(self._on_fail)

    def _on_fail(self) -> None:
        self._active_flow = None
        log.error("verification failed")


def _message_body(event):
    """Body of an EventTimelineItem if it is a text message, else None."""
    content = event.content
    if not content.is_MSG_LIKE():
        return None
    # TimelineItemContent.MSG_LIKE -> MsgLikeContent.kind (MsgLikeKind)
    # -> MESSAGE -> MessageContent (has .body and .msg_type)
    kind = content.content.kind
    if not getattr(kind, "is_MESSAGE", lambda: False)():
        return None
    msg = kind.content
    if not msg.msg_type.is_TEXT():
        return None
    return msg.body


def extract_text_event(event):
    """Extract (sender, body, event_id) from an EventTimelineItem if it is a
    plain text message; None otherwise."""
    if event.is_own:
        return None
    body = _message_body(event)
    if body is None:
        return None
    eid = None
    etid = getattr(event, "event_or_transaction_id", None)
    if etid is not None and getattr(etid, "is_EVENT_ID", lambda: False)():
        eid = etid.event_id
    return event.sender, body, eid


def extract_reply_to(event):
    """Return the event id this message replies to (m.in_reply_to), or None."""
    try:
        content = event.content
        if not content.is_MSG_LIKE():
            return None
        kind = content.content.kind
        if not getattr(kind, "is_MESSAGE", lambda: False)():
            return None
        msg = kind.content
        reply = getattr(msg, "in_reply_to", None)
        if reply is not None and getattr(reply, "event_id", None):
            return reply.event_id
    except Exception:
        return None
    return None


def _text_from_timeline_event(ev):
    """CHANGED: (sender, body, reply_to) aus einem TimelineEvent extrahieren.

    Fuer den Fallback-Fetch ueber Room.load_or_fetch_event (anderer Typ als
    die Timeline-Items: TimelineEvent -> TimelineEventContent.MESSAGE_LIKE
    -> MessageLikeEventContent.ROOM_MESSAGE -> MessageType.TEXT/NOTICE).
    Gibt None zurueck, wenn kein Text-Message-Event."""
    try:
        content = ev.content
        if not getattr(content, "is_MESSAGE_LIKE", lambda: False)():
            return None
        ml = content.content
        if not getattr(ml, "is_ROOM_MESSAGE", lambda: False)():
            return None
        mt = ml.message_type
        body = None
        for variant in ("TEXT", "NOTICE", "EMOTE"):
            if getattr(mt, f"is_{variant}", lambda: False)():
                body = getattr(mt.content, "body", None)
                break
        if not body:
            return None
        reply_to = getattr(ml, "in_reply_to_event_id", None)
        return ev.sender_id, body, reply_to
    except Exception:
        return None


async def reply_parent(timeline, reply_to_event_id, fallback_fetch=None):
    """CHANGED: (sender, body) des angeantworteten Events, oder None.

    Zuerst der SDK-Timeline-Cache; bei Fehler (z. B. korrupter Event-Cache,
    Event nie in die Timeline uebernommen) via fallback_fetch
    (Room.load_or_fetch_event, inkl. Entschluesselung)."""
    try:
        parent = await timeline.get_event_timeline_item_by_event_id(reply_to_event_id)
        if parent is not None:
            body = _message_body(parent)
            if body:
                return getattr(parent, "sender", None), body
            log.info("reply parent %s in timeline but no text body", reply_to_event_id)
    except Exception as exc:
        log.info(
            "reply parent %s not in timeline: %s: %s",
            reply_to_event_id,
            type(exc).__name__,
            exc,
        )
    if fallback_fetch is not None:
        try:
            ev = await fallback_fetch(reply_to_event_id)
            parsed = _text_from_timeline_event(ev)
            if parsed:
                return parsed[0], parsed[1]
            log.info(
                "reply parent %s fetched but not a text message", reply_to_event_id
            )
        except Exception as exc:
            log.warning(
                "reply parent %s fallback fetch failed: %s: %s",
                reply_to_event_id,
                type(exc).__name__,
                exc,
            )
    return None


async def session_ref_from_reply(timeline, reply_to_event_id, fallback_fetch=None):
    """Fetch the replied-to event and extract its routing token, if any.

    Returns (short_id, instance_or_None) or None. Used for reply-based
    routing: answering a bot message in Element routes the next command to
    the session (and instance) that wrote that message.
    """
    body = None
    try:
        parent = await timeline.get_event_timeline_item_by_event_id(reply_to_event_id)
        if parent is not None:
            body = _message_body(parent)
    except Exception as exc:
        log.warning(
            "could not inspect reply target %s: %s: %s",
            reply_to_event_id,
            type(exc).__name__,
            exc,
        )
    # CHANGED: Fallback ueber Room.load_or_fetch_event, falls der SDK-
    # Timeline-Cache korrumpiert ist (Eltern-Event nie in die Timeline
    # uebernommen) — sonst wuerde ein Reply auf eine Bot-Antwort statt
    # der Session-Fortsetzung stumm eine neue Session starten.
    if not body and fallback_fetch is not None:
        try:
            ev = await fallback_fetch(reply_to_event_id)
            parsed = _text_from_timeline_event(ev)
            if parsed:
                body = parsed[1]
        except Exception as exc:
            log.warning(
                "reply-target fallback fetch failed for %s: %s: %s",
                reply_to_event_id,
                type(exc).__name__,
                exc,
            )
    if not body:
        return None
    m = SESSION_REF_RE.search(body)
    if m:
        instance = m.group(1) or m.group(3)
        return m.group(2).lower(), instance
    return None


class RoomTimelineListener:
    """TimelineListener: dispatch new message events to the command handler."""

    def __init__(self, room_id: str, handler, skip_reset: bool = True):
        self.room_id = room_id
        self.handler = handler
        # RESET is the initial backfill — replaying it would re-run commands
        # from old messages on every restart; the raw-sync watchdog covers
        # live events.
        self.skip_reset = skip_reset

    def on_update(self, diff) -> None:
        try:
            self._on_update(diff)
        except Exception:
            log.exception("timeline listener callback failed")

    def _on_update(self, diff) -> None:
        for d in diff:
            variant = next(
                (
                    v
                    for v in (
                        "APPEND",
                        "PUSH_BACK",
                        "INSERT",
                        "SET",
                        "RESET",
                        "CLEAR",
                        "POP_FRONT",
                        "POP_BACK",
                        "REMOVE",
                        "TRUNCATE",
                    )
                    if getattr(d, f"is_{v}", lambda: False)()
                ),
                "?",
            )
            values = getattr(d, "values", None)
            log.info(
                "timeline diff %s items=%d room=%s",
                variant,
                len(values) if values else 0,
                self.room_id,
            )
            if not values or (variant == "RESET" and self.skip_reset):
                continue
            for item in values:
                event = item.as_event()
                if event is None:
                    continue
                log.info(
                    "  event sender=%s own=%s room=%s",
                    event.sender,
                    event.is_own,
                    self.room_id,
                )
                extracted = extract_text_event(event)
                if extracted is None:
                    continue
                sender, body, eid = extracted
                reply_to = extract_reply_to(event)
                spawn_from_callback(
                    self.handler(self.room_id, sender, body, eid, reply_to)
                )


def cleanup_keep_rule(
    devices: list, own_device_id: str, now_ms: int, fresh_ms: int, bot_fresh_ms: int
) -> list:
    """Return the device ids to DELETE from the bot account.

    Keep: the own device (store/device_id) always, and devices named
    'matrix-vibe-bot' seen within the bot freshness window (active bot
    devices of other instances — deleting those would log them out; the
    window is larger than the general one because sibling instances may
    be offline for days, cf. Cleanup-401-Loop 2026-12-18..21). Everything
    else (ad-hoc logins without display name, diag-*, stale devices) is
    deleted.
    """
    out = []
    for d in devices:
        if d.get("device_id") == own_device_id:
            continue
        if (
            d.get("display_name") == "matrix-vibe-bot"
            and (d.get("last_seen_ts") or 0) >= now_ms - bot_fresh_ms
        ):
            continue
        out.append(d["device_id"])
    return out


def _cleanup_devices(cfg: "Config", dry_run: bool = False) -> int:
    """Blocking device hygiene for the bot account; returns number deleted
    (or number that would be deleted in dry-run), -1 on error.

    Single source of truth for the keep rule — used by the `cleanup` CLI
    mode (weekly systemd timer) and by the in-sync check in the watchdog.
    """
    device_file = cfg.data_dir / "device_id"
    if not device_file.exists() or not device_file.read_text().strip():
        log.error(
            "cleanup: %s missing — aborting (own device not identifiable)", device_file
        )
        return -1
    own = device_file.read_text().strip()
    if not cfg.password:
        log.error("cleanup: MATRIX_PASSWORD not set — UIA delete impossible")
        return -1
    session_file = cfg.data_dir / "session.json"
    token = json.loads(session_file.read_text())["access_token"]
    hs = cfg.homeserver.rstrip("/")
    fresh_ms = int(env("MATRIX_CLEANUP_FRESH_HOURS", "48")) * 3600 * 1000
    # CHANGED: eigenes (groesseres) Fenster fuer Sibling-Bot-Devices — die
    # sind tagelang offline, ohne stale zu sein; 48h haetten den Ki-Bot
    # fast ausgeloggt (Cleanup-401-Loop 2026-12-18..21).
    bot_fresh_ms = int(env("MATRIX_CLEANUP_BOT_FRESH_HOURS", "336")) * 3600 * 1000
    now_ms = int(time.time() * 1000)

    def call(path, body=None):
        req = urllib.request.Request(
            hs + path,
            method="POST" if body is not None else "GET",
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    devices = call("/_matrix/client/v3/devices")["devices"]
    to_delete = cleanup_keep_rule(devices, own, now_ms, fresh_ms, bot_fresh_ms)
    log.info(
        "cleanup: %d device(s) on account, %d to delete (own %s kept)",
        len(devices),
        len(to_delete),
        own,
    )
    if dry_run:
        for d in to_delete:
            log.info("cleanup DRY_RUN would delete %s", d)
        return len(to_delete)
    if not to_delete:
        return 0
    # CHANGED: /delete_devices antwortet auf den ersten auth-losen POST mit
    # HTTP 401 + UIA-Session — urllib wirft dafuer HTTPError, statt den Body
    # als JSON zu liefern. 401 abfangen, Session aus dem Body lesen und mit
    # Auth wiederholen (bisher crashte der Pfad hier -> Cleanup-401-Loop).
    try:
        call("/_matrix/client/v3/delete_devices", {"devices": to_delete})
        session = None  # Server akzeptierte ohne UIA (nicht spec-konform)
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise
        body = json.loads(exc.read().decode())
        session = body.get("session")
        if not session:
            log.error(
                "cleanup: no UIA session in 401 body (flows=%s)",
                [f.get("stages") for f in body.get("flows", [])],
            )
            return -1
    auth = {
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": cfg.user_id},
        "password": cfg.password,
        "session": session,
    }
    try:
        resp = call(
            "/_matrix/client/v3/delete_devices", {"auth": auth, "devices": to_delete}
        )
    except urllib.error.HTTPError as exc:
        # falsches Passwort / unerwartete UIA-Stufe -> klar loggen statt Loop
        log.error("cleanup: delete_devices failed after UIA: HTTP %d", exc.code)
        return -1
    log.info("cleanup: delete_devices -> %s", resp)
    return len(to_delete)


async def cleanup_devices(cfg: "Config", dry_run: bool = False) -> int:
    """Non-blocking wrapper around _cleanup_devices (safe for the sync loop)."""
    return await asyncio.to_thread(_cleanup_devices, cfg, dry_run)


async def raw_sync_watchdog(
    cfg, timeline, handler, state: dict, fallback_fetch=None, client=None
) -> None:
    """Detect new events in the target room via a raw client-server long poll
    and dispatch them (decrypted via the SDK timeline).

    The SDK's sliding-sync room list does not reliably deliver live timeline
    updates for this room on our server, so detection uses the plain /sync
    API; decryption still goes through the SDK. The initial poll positions at
    "now", so the backlog is not re-processed."""
    import urllib.parse
    import urllib.request

    session_file = cfg.data_dir / "session.json"
    token = json.loads(session_file.read_text())["access_token"]
    base = cfg.homeserver.rstrip("/") + "/_matrix/client/v3/sync"
    flt = json.dumps({"room": {"timeline": {"limit": 50}}})

    def fetch(since, timeout_ms):
        url = f"{base}?timeout={timeout_ms}&filter={urllib.parse.quote(flt)}"
        if since:
            url += f"&since={urllib.parse.quote(since)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=timeout_ms / 1000 + 20) as r:
            return json.load(r)

    resp = await asyncio.to_thread(fetch, None, 0)
    since = resp["next_batch"]
    state["last_sync_ok"] = time.time()
    log.info("raw sync watchdog started (since=%s)", since)
    seen = set()
    every_polls = int(env("MATRIX_CLEANUP_EVERY_POLLS", "20"))
    polls = 0
    while True:
        try:
            resp = await asyncio.to_thread(fetch, since, 15000)
        except Exception as exc:
            state["last_sync_err"] = time.time()
            state["last_sync_err_text"] = f"{type(exc).__name__}: {exc}"
            log.warning(
                "raw sync poll failed: %s: %s — retrying in 5s", type(exc).__name__, exc
            )
            await asyncio.sleep(5)
            continue
        state["last_sync_ok"] = time.time()
        since = resp.get("next_batch", since)
        # In-sync device hygiene: every N polls check the account devices and
        # delete stale/foreign ones (cheap GET first, UIA delete only when
        # needed). Must never disturb the sync loop — all errors are logged
        # and swallowed.
        polls += 1
        if every_polls > 0 and polls % every_polls == 0:
            try:
                n = await cleanup_devices(cfg)
                if n:
                    log.info("in-sync cleanup deleted %d device(s)", n)
            except Exception as exc:
                log.warning(
                    "in-sync cleanup failed (ignored): %s: %s", type(exc).__name__, exc
                )
            # CHANGED: sichtbare Warnung, wenn Events erlaubter Sender dauerhaft
            # unentschluesselbar bleiben (z. B. Raum-Key nie angekommen); sendet
            # auch eine Recovery-Meldung, sobald die Entschlüsselung wieder klappt
            try:
                warn = undecrypted_warning(cfg, time.time())
                if warn and client is not None:
                    await send_text(client, cfg.room_id, warn, 4000)
                    log.warning(
                        "posted undecrypted-events notice to %s: %s",
                        cfg.room_id,
                        warn[:60],
                    )
            except Exception as exc:
                log.warning(
                    "undecrypted warning failed (ignored): %s: %s",
                    type(exc).__name__,
                    exc,
                )
        room = resp.get("rooms", {}).get("join", {}).get(cfg.room_id) or {}
        log.info(
            "raw sync poll ok (since=%s, room events=%d)",
            since,
            len(room.get("timeline", {}).get("events", [])),
        )
        for ev in room.get("timeline", {}).get("events", []):
            eid = ev.get("event_id")
            sender = ev.get("sender")
            if not eid or eid in seen:
                continue
            seen.add(eid)
            log.info("watchdog event %s from %s (%s)", eid, sender, ev.get("type"))
            if sender == cfg.user_id:
                continue
            # CHANGED: verschluesselte Events erlaubter Sender merken —
            # bleiben sie unentschluesselbar, warnt der Bot sichtbar im Raum
            if ev.get("type") == "m.room.encrypted":
                undecrypted_note(eid, sender, cfg)
            if len(seen) > 2000:
                seen.clear()
            # CHANGED: Reply-Relation roh aus dem Sync-Event lesen (liegt bei
            # verschluesselten Events unverschluesselt am Event-Content).
            # Deckt beide Varianten ab: klassische Replies (m.in_reply_to)
            # und Thread-Antworten (rel_type m.thread, event_id = Thread-Root)
            # — der SDK-Timeline-Extraktor (extract_reply_to) liest nur
            # klassische Replies.
            rel = (ev.get("content") or {}).get("m.relates_to") or {}
            raw_reply_to = None
            irt = (rel.get("m.in_reply_to") or {}).get("event_id")
            if irt:
                raw_reply_to = irt
            elif rel.get("rel_type") == "m.thread" and rel.get("event_id"):
                raw_reply_to = rel.get("event_id")
            asyncio.create_task(
                _dispatch_event(
                    cfg,
                    timeline,
                    handler,
                    eid,
                    fallback_fetch=fallback_fetch,
                    raw_reply_to=raw_reply_to,
                )
            )


async def _dispatch_event(
    cfg, timeline, handler, event_id: str, fallback_fetch=None, raw_reply_to=None
) -> None:
    # get_event_timeline_item_by_event_id returns an EventTimelineItem directly
    # (not a TimelineItem wrapper), so there is no as_event() here.
    try:
        event = None
        # CHANGED: retry the timeline lookup. The raw-sync watchdog can see an
        # event before the SDK timeline has applied it (race on slow sliding
        # syncs); the old single attempt dropped !vibe commands with
        # "Item with given event ID not found". Only that specific error is
        # retried; anything else re-raises immediately.
        for attempt in range(10):  # up to ~13.5s, covers slow sliding syncs
            try:
                event = await timeline.get_event_timeline_item_by_event_id(event_id)
                break
            except Exception as exc:
                if "Item with given event ID not found" not in str(exc) or attempt == 9:
                    raise
                log.info(
                    "timeline item %s not applied yet (attempt %d/10), retrying",
                    event_id,
                    attempt + 1,
                )
                await asyncio.sleep(1.5)
        extracted = extract_text_event(event)
        if extracted is None:
            # CHANGED: pending nur abbauen, wenn der Inhalt wirklich
            # entschlüsselt war — UTD-Items bleiben pending (Warnung!)
            if _is_decrypted(event):
                undecrypted_resolve(event_id)
            return
        undecrypted_resolve(event_id)
        sender, body, _ = extracted
        # CHANGED: SDK-Extraktion zuerst; findet sie keine Reply-Relation
        # (z. B. Thread-Antworten), faellt die rohe Relation aus dem
        # Sync-Event zurueck.
        reply_to = extract_reply_to(event) or raw_reply_to
        log.info(
            "new event %s from %s (reply_to=%s): %s",
            event_id,
            sender,
            reply_to,
            body[:80],
        )
        await handler(cfg.room_id, sender, body, event_id, reply_to)
    except Exception as exc:
        # CHANGED: Fallback fuer korrupten SDK-Event-Cache (matrix-sdk
        # event_linked_chunk "item index is invalid" — danach werden Events
        # nie mehr in die Timeline uebernommen und alle Retries laufen leer).
        # Versuch, das Event via Room.load_or_fetch_event vom Server zu
        # holen (inkl. Entschluesselung) und zu verarbeiten; DANACH in jedem
        # Fall kontrolliert neu starten (os._exit(75), systemd Restart=always)
        # — die Timeline ist nach erschöpften Retries praktisch immer tot,
        # und ohne Restart gingen alle Folgenachrichten verloren.
        if "Item with given event ID not found" in str(exc):
            parsed = None
            ev = None
            if fallback_fetch is not None:
                try:
                    ev = await fallback_fetch(event_id)
                    parsed = _text_from_timeline_event(ev)
                except Exception:
                    log.exception("fallback fetch for %s failed", event_id)
            if parsed:
                sender, body, reply_to = parsed
                log.warning(
                    "event %s never reached the timeline (event cache "
                    "corrupt?) — recovered via load_or_fetch_event, "
                    "processing",
                    event_id,
                )
                try:
                    await handler(cfg.room_id, sender, body, event_id, reply_to)
                except Exception:
                    log.exception("handler failed for recovered event %s", event_id)
                # Der Handler wartet run_vibe ab — die Antwort ist raus, bevor
                # wir hier neu starten.
                log.warning("event cache corrupt — exiting for clean restart")
                os._exit(75)
            else:
                # CHANGED: Diagnose — was hat der Fallback geliefert?
                # (z. B. unentschluesseltes Event -> anderer Content-Typ)
                content_type = None
                try:
                    content_type = type(ev.content).__name__ if ev is not None else None
                except Exception:
                    pass
                log.warning(
                    "event %s unrecoverable (fetch=%s, content=%s) — "
                    "message lost, user must re-send",
                    event_id,
                    type(ev).__name__ if ev is not None else None,
                    content_type,
                )
                # CHANGED: unentschluesselbares Event (Room-Key fehlt) ->
                # Pending registrieren, damit der Watchdog sichtbar warnt
                # (auch nach Restart, dank persistenter Pending-Notes).
                sender = getattr(ev, 'sender', None) if ev is not None else None
                if sender and is_allowed_sender(
                    sender, cfg.allowed_senders, cfg.admin_user
                ):
                    undecrypted_note(event_id, sender, cfg)
                if ev is None:
                    # kein Event vom Server holbar -> korrupter Event-Cache
                    log.warning("event cache corrupt — exiting for clean restart")
                    os._exit(75)
                # CHANGED: Event vorhanden, aber unentschluesselbar (Room-Key
                # fehlt) — ein Restart hilft nicht (Key existiert nirgends).
                # Der Watchdog warnt im Raum, dann normal weitermachen.
                log.info(
                    "event %s undecryptable (room key missing) — "
                    "continuing without restart",
                    event_id,
                )
                return
        # CHANGED: exc text dropped from the message (TRY401) — log.exception
        # already appends the full traceback.
        log.exception("dispatch event %s failed: %s", event_id, type(exc).__name__)


async def bot_mode(cfg: Config) -> None:
    global _UNDECRYPTED_PENDING_FILE
    # CHANGED: persistente Pending-Notes (Ueberleben von Restarts) laden.
    _UNDECRYPTED_PENDING_FILE = str(cfg.data_dir / 'undecrypted-pending.json')
    _load_undecrypted_pending()
    client = await build_client(cfg, cfg.data_dir)
    # Normalize to the full MXID (@user:server): MATRIX_USER_ID may be just the
    # localpart, but identity lookups and sender comparisons need the full id.
    if client.user_id():
        cfg.user_id = client.user_id()
    if client.device_id():
        cfg.device_id = client.device_id()
    await log_fingerprint(client)
    await ensure_recovery(client, cfg.data_dir)
    await ensure_cross_signing(client, cfg)
    cfg.room_id = await resolve_room_id(client, cfg.room_id)

    if not cfg.allowed_senders and not cfg.admin_user:
        log.warning(
            "no MATRIX_ALLOWED_SENDERS and no MATRIX_ADMIN_USER set — "
            "everyone in the room can trigger commands"
        )

    handled_events: set = set()
    # Runtime state for `!vibe status` (per instance, in-memory only).
    state = {
        "started": time.time(),
        "last_sync_ok": None,
        "last_sync_err": None,
        "last_sync_err_text": "",
        "last_cmd": None,
        "cmds": 0,
    }

    async def handle_message(
        room_id: str,
        sender: str,
        body: str,
        event_id: str | None = None,  # CHANGED: explicit Optional (RUF013)
        reply_to: str | None = None,
    ) -> None:  # CHANGED: explicit Optional (RUF013)
        if room_id != cfg.room_id or sender == cfg.user_id:
            return
        if event_id:
            if event_id in handled_events:
                return
            handled_events.add(event_id)
            if len(handled_events) > 2000:
                handled_events.clear()
        if body.strip() == "!trust":
            if sender != cfg.admin_user:
                log.warning("!trust attempt from non-admin %s", sender)
                return
            status = await verification_status_text(client, sender)
            log.info("!trust from %s: %s", sender, status)
            await send_text(
                client, cfg.room_id, f"trust status: {status}", cfg.max_chunk
            )
            return
        if body.strip() == "!verify":
            if not is_allowed_sender(sender, cfg.allowed_senders, cfg.admin_user):
                log.info("!verify attempt from non-allowed sender %s", sender)
                return
            try:
                controller = await client.get_session_verification_controller()
                await controller.request_user_verification(sender)
                await send_text(
                    client,
                    cfg.room_id,
                    f"verification request sent to {sender} — "
                    "confirm the emojis in Element",
                    cfg.max_chunk,
                )
            except Exception as exc:
                log.error("!verify failed: %s: %s", type(exc).__name__, exc)
            return
        if body.strip() == "!check":
            # Admin-only like !trust: the remediation touches account-wide
            # crypto state (bootstrap, SAS requests).
            if sender != cfg.admin_user:
                log.info("!check attempt from non-admin %s", sender)
                return
            try:
                report = await check_command(cfg, client)
                await send_text(client, cfg.room_id, report, cfg.max_chunk)
            except Exception as exc:
                log.error("!check failed: %s: %s", type(exc).__name__, exc)
                await send_text(
                    client,
                    cfg.room_id,
                    f"!check failed: {type(exc).__name__}: {exc}",
                    cfg.max_chunk,
                )
            return
        if not is_allowed_sender(sender, cfg.allowed_senders, cfg.admin_user):
            log.info("ignoring command from non-allowed sender %s", sender)
            return
        tag, prompt = parse_instance_command(body, cfg.prefix)
        # CHANGED: Reply auf eine Bot-eigene Nachricht gilt auch ohne Praefix
        # als Kommando (erwarteter Workflow: auf die Antwort zurueckfragen).
        # Nur Antworten auf EIGENE Nachrichten (parent sender == cfg.user_id),
        # damit mehrere Bot-Instanzen im Raum nicht doppelt antworten — auf
        # Nachrichten einer anderen Instanz weiterhin mit Praefix
        # (!vibe@<instance> ...) antworten. Das Session-Routing unten
        # setzt die Session des Parent-Messages fort.
        if not prompt and reply_to:
            parent = await reply_parent(
                timeline, reply_to, fallback_fetch=fetch_event_fallback
            )
            if parent and parent[0] == cfg.user_id:
                log.info("reply to bot message without prefix — treating as command")
                tag, prompt = "", body.strip()
        if not prompt:
            return
        # Instance routing: !vibe@<instance> is only handled by that instance.
        if tag:
            if cfg.instance_name and tag != cfg.instance_name:
                log.info(
                    "command for instance @%s — not me (%s), ignoring",
                    tag,
                    cfg.instance_name,
                )
                return
            if (
                cfg.known_instances
                and tag not in cfg.known_instances
                and cfg.instance_name == cfg.default_instance
            ):
                await send_text(
                    client,
                    cfg.room_id,
                    "unbekannte Instanz @"
                    + tag
                    + " — bekannt: "
                    + ", ".join("@" + i for i in cfg.known_instances),
                    cfg.max_chunk,
                )
                return
        # `!vibe status` is answered by EVERY instance when untagged (each
        # reports its own state; a missing answer = instance down). With a tag
        # only the tagged instance answers.
        if prompt.strip().lower() == "status":
            state["cmds"] += 1
            state["last_cmd"] = {"ts": time.time(), "body": "status"}
            await send_text(client, cfg.room_id, status_text(cfg, state), cfg.max_chunk)
            return
        # Relay management (CHANGED): listing and deactivation operate on the
        # relay marker dir of EACH instance (relay state is per-host), so both
        # are answered like `status` by every instance (untagged) or the
        # tagged one only. Deactivation accepts a short [s:xxxxxxxx] prefix
        # or 'all'.
        low = prompt.strip().lower()
        if low == "relay session" or low.startswith("relay session deactivate"):
            parts_ = low.split()
            inst = f"[{cfg.instance_name}] " if cfg.instance_name else ""
            if len(parts_) == 2:
                # Routing-faehige Kurz-Tokens ausgeben — lookup_session()
                # loest nur 8-Zeichen-Kuerzel auf, eine komplette UUID im
                # [s:...]-Token wuerde "unbekannte Session" liefern.
                on = ["[s:" + i[:8] + "]" for i in relay_on_ids(cfg.data_dir)]
                await send_text(
                    client,
                    cfg.room_id,
                    inst + "relay AN fuer: " + (", ".join(on) if on else "(niemanden)"),
                    cfg.max_chunk,
                )
                return
            target = parts_[3] if len(parts_) > 3 else ""
            if not target:
                await send_text(
                    client,
                    cfg.room_id,
                    inst + "usage: relay session deactivate <id|all>",
                    cfg.max_chunk,
                )
                return
            removed = relay_deactivate(cfg.data_dir, target)
            await send_text(
                client,
                cfg.room_id,
                inst
                + "relay deaktiviert: "
                + (", ".join(r[:8] for r in removed) if removed else "(keine Treffer)"),
                cfg.max_chunk,
            )
            return
        # Untagged commands are only handled by the default instance — otherwise
        # every bot instance in the room would answer the same command.
        if (
            not tag
            and cfg.instance_name
            and cfg.default_instance
            and cfg.instance_name != cfg.default_instance
        ):
            log.info(
                "untagged command — default instance is %s, not me (%s), ignoring",
                cfg.default_instance,
                cfg.instance_name,
            )
            return
        # Static help text: the (default) instance answers, no per-instance
        # duplication like `status`.
        if prompt.strip().lower() == "help":
            await send_text(client, cfg.room_id, help_text(cfg), cfg.max_chunk)
            return
        # Optional routing token [s:xxxxxxxx] (or [<instance> s:xxxxxxxx] /
        # [s:xxxxxxxx@<instance>]): resume that Vibe session instead of
        # starting a new one. Without a token a new one-shot session is started
        # (previous behaviour).
        ref_short, ref_instance, prompt = extract_session_ref(prompt)
        if ref_instance and cfg.instance_name and ref_instance != cfg.instance_name:
            log.info(
                "session ref for instance @%s — not me (%s), ignoring",
                ref_instance,
                cfg.instance_name,
            )
            return
        if not ref_short and reply_to:
            # Reply in Element on a bot answer -> route to that session.
            # CHANGED: fallback_fetch mitgeben fuer den Fall, dass der
            # SDK-Event-Cache korrumpiert ist (Eltern-Event nicht in der
            # Timeline) — sonst startet ein Reply stumm eine neue Session.
            ref = await session_ref_from_reply(
                timeline, reply_to, fallback_fetch=fetch_event_fallback
            )
            if ref:
                ref_short, ref_instance = ref
                if (
                    ref_instance
                    and cfg.instance_name
                    and ref_instance != cfg.instance_name
                ):
                    log.info(
                        "reply-routing to instance @%s — not me (%s), ignoring",
                        ref_instance,
                        cfg.instance_name,
                    )
                    return
                log.info("reply-routing via %s -> [s:%s]", reply_to, ref_short)
        resume_session = None
        if ref_short:
            resume_session = lookup_session(cfg.data_dir, ref_short)
            if resume_session is None:
                hint = f" auf Instanz {cfg.instance_name}" if cfg.instance_name else ""
                await send_text(
                    client,
                    cfg.room_id,
                    f"[s:{ref_short}] unbekannte Session{hint} — ich kenne nur die, "
                    "die bereits in diesen Raum geschrieben haben.",
                    cfg.max_chunk,
                )
                return
            log.info("routing command to session %s (%s)", resume_session, ref_short)
        log.info(
            "command from %s%s: %s", sender, f" @{tag}" if tag else "", prompt[:80]
        )
        state["cmds"] += 1
        state["last_cmd"] = {"ts": time.time(), "body": prompt[:40]}
        await cleanup_stale_acks(cfg, client)
        ack = f"[{cfg.instance_name}] …" if cfg.instance_name else "…"
        ack_sent = await send_text(client, cfg.room_id, ack, cfg.max_chunk)
        # CHANGED: Ack-Event-Id merken — der Hook redactet den Ack, sobald
        # die echte Antwort gepostet ist (bei Resumed-Commands ist das
        # Session-Kuerzel bekannt, bei neuen Sessions zuert leer).
        if ack_sent:
            record_ack_pending(
                cfg,
                ack_sent[0],
                session_short(resume_session) if resume_session else "",
            )
        # The post_llm hook of the vibe subprocess posts the final answer with
        # its [s:...] prefix. We only send the answer ourselves if the hook
        # did not (fallback, e.g. hook broken) — detected via hook-last.json.
        state_file = cfg.data_dir / "hook-last.json"
        try:
            before = state_file.read_text()
        except Exception:
            before = ""
        answer = await run_vibe(cfg, prompt, resume_session=resume_session)
        try:
            after = state_file.read_text()
        except Exception:
            after = ""
        if after == before:
            fallback_prefix = ""
            if resume_session:
                short = session_short(resume_session)
                fallback_prefix = (
                    f"[{cfg.instance_name} s:{short}]\n"
                    if cfg.instance_name
                    else f"[s:{short}]\n"
                )
            await send_text(
                client, cfg.room_id, fallback_prefix + answer, cfg.max_chunk
            )
            # CHANGED: Fallback-Antwort ersetzt ebenfalls den Ack.
            await redact_ack_for_answer(
                cfg, client, session_short(resume_session) if resume_session else ""
            )

    # Make sure we are in the configured room (join by id or alias).
    if client.get_room(cfg.room_id) is None:
        try:
            await client.join_room_by_id_or_alias(cfg.room_id, [])
            log.info("joined configured room %s", cfg.room_id)
        except Exception as exc:
            log.error(
                "joining configured room %s failed: %s: %s",
                cfg.room_id,
                type(exc).__name__,
                exc,
            )

    # SAS / cross-signing verification controller (auto-accept + confirm).
    controller = None
    try:
        controller = await client.get_session_verification_controller()
        controller.set_delegate(VerificationDelegate(controller, cfg.data_dir))
        log.info("verification controller ready (auto-accept SAS)")
    except Exception as exc:
        log.error(
            "verification controller setup failed: %s: %s", type(exc).__name__, exc
        )

    # One-shot auto verification for fresh setups: MATRIX_AUTO_REQUEST_VERIFICATION
    # holds comma-separated user IDs; we request user verification once (until the
    # `verified` marker exists). The other side sees an incoming verification
    # request in Element and accepts it there; we auto-confirm the SAS side.
    # This avoids Element targeting a stale bot device when initiating from its
    # side (the bot account must have exactly one device — see README).
    for target in pending_auto_verify(
        cfg.data_dir, env("MATRIX_AUTO_REQUEST_VERIFICATION")
    ):
        if controller is None:
            break
        try:
            await controller.request_user_verification(target)
            log.info(
                "requested user verification with %s — accept it in Element", target
            )
        except Exception as exc:
            log.error(
                "request_user_verification(%s) failed: %s: %s",
                target,
                type(exc).__name__,
                exc,
            )

    # Sliding Sync keeps the SDK-side crypto pipeline running (to-device
    # events, key gossiping, key backup, verification). New messages are
    # detected by the raw-sync watchdog below; a timeline listener is attached
    # as a second path. Both are deduplicated by event id in handle_message.
    # NOTE: do NOT run a classic sync_once_v2 on this client — the sync
    # service's encryption connection would then reuse the classic sync token
    # as `extensions.to_device.since`, which the sliding-sync endpoint rejects
    # with 400 and the whole sync loop dies.
    sync_service = await client.sync_service().finish()
    await sync_service.start()
    room = None
    for _ in range(30):  # rooms appear in the base client once sync ran
        room = client.get_room(cfg.room_id)
        if room is not None:
            break
        await asyncio.sleep(1)
    if room is None:
        raise RuntimeError(f"room {cfg.room_id} not known to client")
    # CHANGED: Server-seitig fehlende Device-Keys heilen (Crypto-Store-Reset
    # + Exit; systemd startet neu, Recovery-Key re-adoptiert die Identity).
    # Bewusst erst NACH dem ersten Sync: ein frischer Store laedt die Keys
    # genau dann hoch — ein frueherer Check wuerde eine Endlos-Reset-Schleife
    # ausloesen. Kurze Wartezeit gibt dem Upload Gelegenheit, bevor gehielt.
    for _ in range(8):
        if await asyncio.to_thread(own_device_keys_present, cfg):
            break
        await asyncio.sleep(3)
    else:
        if await asyncio.to_thread(heal_missing_device_keys, cfg):
            os._exit(76)
    timeline = await room.timeline()
    # CHANGED: Startup-Scan — unentschluesselbare Events erlaubter Sender
    # der letzten Timeline-Items ins PendingTracking aufnehmen, damit der
    # Watchdog auch Events warnt, die waehrend eines Bot-Ausfalls ankamen
    # (Boot-Fenster-Luecke). UNSURE: timeline.items-API im installierten SDK;
    # Fehler werden nur geloggt, der Bot startet normal weiter.
    try:
        for item in list(getattr(timeline, 'items', None) or [])[-50:]:
            event_id = getattr(item, 'event_id', None)
            sender = getattr(item, 'sender', None)
            if not event_id or not sender or sender == cfg.user_id:
                continue
            if not is_allowed_sender(sender, cfg.allowed_senders, cfg.admin_user):
                continue
            if not _is_decrypted(item):
                undecrypted_note(event_id, sender, cfg)
    except Exception:
        log.exception('startup undecrypted scan failed (ignored)')

    # CHANGED: Fallback-Fetch ueber Room.load_or_fetch_event (Server-Fetch
    # inkl. Entschluesselung) — rettet Nachrichten, wenn der SDK-Event-Cache
    # korrumpiert ist (Events erscheinen dann nie in der Timeline). Wird an
    # den Watchdog (Dispatch) und das Reply-Routing durchgereicht.
    async def fetch_event_fallback(event_id: str):
        return await room.load_or_fetch_event(event_id)

    await timeline.add_listener(RoomTimelineListener(cfg.room_id, handle_message))
    watchdog = asyncio.create_task(
        raw_sync_watchdog(
            cfg,
            timeline,
            handle_message,
            state,
            fallback_fetch=fetch_event_fallback,
            client=client,
        )
    )
    log.info(
        "listening in %s (prefix %r, instance %r, default %r)",
        cfg.room_id,
        cfg.prefix,
        cfg.instance_name or "-",
        cfg.default_instance or "-",
    )

    try:
        await asyncio.Event().wait()  # run forever
    finally:
        watchdog.cancel()
        try:
            await sync_service.stop()
        except Exception:
            pass


async def hook_mode(cfg: Config) -> None:
    """post_llm/post_agent hook: read payload from stdin, post response_text.

    Uses post_llm (not only post_agent): post_agent fires only when the turn
    *ends* — in an interactive session that is the next user message, so the
    Matrix post would always lag one turn behind and the last answer would
    never arrive. post_llm fires immediately after each model response; we
    only post final answers (finish_reason != "tool_call"). A small state
    file dedupes in case both hook types ever fire for the same answer.
    """
    try:
        payload = json.loads(sys.stdin.read())
    except json.JSONDecodeError:
        log.warning("hook: stdin is not JSON, ignoring")
        return
    event = payload.get("hook_event_name")
    if event == "post_llm" and payload.get("finish_reason") == "tool_call":
        return  # intermediate response with tool calls — not a final answer
    if event not in ("post_agent", "post_llm"):
        return
    text = (payload.get("response_text") or "").strip()
    if not text:
        return
    # Prefix every posted answer with its session id so the reader can see
    # which Vibe session it came from (and route follow-ups via [s:...]).
    session_id = payload.get("session_id") or ""
    if not relay_active(cfg.data_dir, session_id):
        log.info(
            "hook: relay AUS fuer session %s — Antwort wird nicht gepostet",
            session_id or "?",
        )
        return
    short = record_session(cfg.data_dir, session_id) if session_id else ""
    if short:
        if cfg.instance_name:
            text = f"[{cfg.instance_name} s:{short}]\n{text}"
        else:
            text = f"[s:{short}]\n{text}"
    turn_id = payload.get("turn_id") or ""
    digest = hashlib.sha256(text.encode()).hexdigest()
    state_file = cfg.data_dir / "hook-last.json"
    try:
        last = json.loads(state_file.read_text())
        if last.get("turn_id") == turn_id and last.get("digest") == digest:
            log.info("hook: answer already posted (turn %s), skipping", turn_id)
            return
    except Exception:
        pass
    # Persistent turn dedupe: Vibe re-fires post_llm hooks for old turns on
    # journal replay/resume — hook-last.json only covers the newest turn, so
    # without this an old answer would be re-posted (duplicate "old message
    # arrives late"). Keep the last 100 posted turn ids.
    turns_file = cfg.data_dir / "posted-turns.json"
    posted_turns: list = []
    try:
        loaded = json.loads(turns_file.read_text())
        if isinstance(loaded, list):
            posted_turns = [t for t in loaded if isinstance(t, str)]
    except Exception:
        pass
    if turn_id and turn_id in posted_turns:
        log.info("hook: turn %s already posted earlier (replay), skipping", turn_id)
        return
    # Serialize concurrent hook runs (e.g. several Vibe sessions) on the
    # shared hook store via an exclusive lock.
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    # CHANGED: noqa ASYNC230 — the exclusive flock must be held across the
    # awaits below; moving it to a thread would change lock semantics.
    with open(cfg.data_dir / "hook.lock", "w") as lock_file:  # noqa: ASYNC230
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        client = await build_client(cfg, cfg.data_dir)
        if client.user_id():
            cfg.user_id = client.user_id()
        # Cache the resolved room id — resolving the alias is a server call
        # and the homeserver can be slow; the hook must stay fast.
        cache_file = cfg.data_dir / "room-id.cache"
        try:
            cached = cache_file.read_text().strip()
        except Exception:
            cached = ""
        if cached:
            cfg.room_id = cached
        else:
            cfg.room_id = await resolve_room_id(client, cfg.room_id)
            try:
                cache_file.write_text(cfg.room_id + "\n")
            except Exception:
                pass
        # NOTE: no classic sync_once_v2 here — it would write a classic sync
        # token into the store, which the long-running bot's sliding-sync
        # encryption connection then rejects (400 on to_device.since). The
        # bot process keeps the crypto store warm; sending only needs the
        # persisted crypto state.
        try:
            await maybe_await(client.encryption().wait_for_e2ee_initialization_tasks())
        except Exception as exc:
            log.warning("e2ee init wait failed (continuing): %s", exc)
        room = client.get_room(cfg.room_id)
        if room is None:
            log.info("hook: room %s not joined yet — joining", cfg.room_id)
            room = await client.join_room_by_id_or_alias(cfg.room_id, [])
        await send_text(client, cfg.room_id, text, cfg.max_chunk)
        # CHANGED: "..."-Ack des Bots zur finalen Antwort redacten — die
        # Antwort selbst ersetzt die Empfangsbestaetigung im Raum.
        await redact_ack_for_answer(cfg, client, short)
        try:
            state_file.write_text(
                json.dumps(
                    {"turn_id": turn_id, "digest": digest, "session_id": session_id}
                )
            )
            if turn_id:
                posted_turns.append(turn_id)
                turns_file.write_text(json.dumps(posted_turns[-100:]))
        except Exception as exc:
            log.warning("hook: could not persist dedupe state: %s", exc)
        log.info(
            "hook: posted answer to %s (session %s, turn %s)",
            cfg.room_id,
            short or "?",
            turn_id,
        )


def relay_dir(data_dir: Path) -> Path:
    return data_dir / "relay"


def relay_active(data_dir: Path, session_id: str) -> bool:
    """Per-session relay switch: only sessions with a relay/<id>.on marker
    (or bot-spawned runs via MATRIX_RELAY=1) are mirrored to Matrix."""
    if os.environ.get("MATRIX_RELAY") == "1":
        return True
    if not session_id:
        return False
    return (relay_dir(data_dir) / f"{session_id}.on").exists()


def relay_on_ids(data_dir: Path) -> list:
    """All session ids with an active relay marker, sorted."""
    rd = relay_dir(data_dir)
    return sorted(p.stem for p in rd.glob("*.on")) if rd.is_dir() else []


def relay_deactivate(data_dir: Path, target: str) -> list:
    """Remove relay markers: target 'all' removes every marker, otherwise
    every session id starting with target (short-id prefix match, like the
    [s:xxxxxxxx] routing tokens). Returns the removed full session ids."""
    rd = relay_dir(data_dir)
    removed = []
    if not rd.is_dir():
        return removed
    t = target.lower()
    for p in sorted(rd.glob("*.on")):
        if t == "all" or p.stem.lower().startswith(t):
            p.unlink()
            removed.append(p.stem)
    return removed


def _detect_session_id() -> str:
    """Best-effort: session id of the vibe process we descend from.

    Parses `--resume <id>` from an ancestor vibe-rs cmdline; falls back to the
    most recently touched session dir under ~/.vibe/logs/session/unified.
    """
    try:
        pid = os.getpid()
        for _ in range(15):
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
            m = re.search(r"--resume[ =](\S+)", cmd)
            if m:
                prefix = m.group(1)
                unified = Path.home() / ".vibe/logs/session/unified"
                if unified.is_dir():
                    for d in unified.iterdir():
                        if d.name.startswith(prefix):
                            return d.name
                return prefix
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().split(")")[-1].split()[1])
            if pid <= 1:
                break
    except Exception:
        pass
    try:
        unified = Path.home() / ".vibe/logs/session/unified"
        newest = max(unified.iterdir(), key=lambda d: d.stat().st_mtime)
        return newest.name
    except Exception:
        return ""


def relay_mode(data_dir: Path, action: str, session_id: str = "") -> None:
    """Toggle the Matrix relay for one session: on | off | status [session_id]."""
    rd = relay_dir(data_dir)
    if action == "status":
        sid = session_id or _detect_session_id()
        on = sorted(p.stem for p in rd.glob("*.on")) if rd.is_dir() else []
        state = (
            "AN (bot-run via MATRIX_RELAY=1)"
            if os.environ.get("MATRIX_RELAY") == "1"
            else ("AN" if (sid and (rd / f"{sid}.on").exists()) else "AUS")
        )
        print(f"session: {sid or '(unbekannt)'}")
        print(f"relay dieser session: {state}")
        print(f"relay AN fuer: {', '.join(on) if on else '(niemanden)'}")
        return
    sid = session_id or _detect_session_id()
    if not sid:
        sys.stderr.write("could not detect session id — pass it explicitly\n")
        sys.exit(2)
    rd.mkdir(parents=True, exist_ok=True)
    marker = rd / f"{sid}.on"
    if action == "on":
        marker.touch()
        print(f"relay AN fuer session {sid}")
    elif action == "off":
        marker.unlink(missing_ok=True)
        print(f"relay AUS fuer session {sid}")
    else:
        sys.stderr.write(f"unknown action {action!r} — use on|off|status\n")
        sys.exit(2)


async def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["bot", "hook", "relay", "cleanup"])
    parser.add_argument(
        "arg1",
        nargs="?",
        default="",
        help="relay mode: on|off|status; cleanup mode: dry-run",
    )
    parser.add_argument(
        "arg2", nargs="?", default="", help="relay mode: optional session id"
    )
    args = parser.parse_args()
    if not SDK_AVAILABLE and args.mode in ("bot", "hook"):
        sys.stderr.write(
            "matrix-sdk-python is not installed. Run: pip install \"matrix-sdk-python>=0.18\"\n"
        )
        sys.exit(2)
    init_sdk_platform()
    base = Path(
        os.environ.get("MATRIX_DATA_DIR", str(Path.home() / ".vibe/matrix/store"))
    )
    # Hook runs are short-lived and concurrent with the bot: share the bot's
    # store (the builder configures the MULTI_PROCESS cross-process lock, so
    # concurrent access is safe) so hook messages are sent as the bot's own
    # cross-signed device instead of piling up fresh unsigned devices.
    # MATRIX_HOOK_DATA_DIR can still force a separate store.
    data_dir = (
        base
        if args.mode in ("bot", "cleanup")
        else Path(os.environ.get("MATRIX_HOOK_DATA_DIR", str(base)))
    )
    if args.mode == "hook":
        # Vibe discards hook stderr — without a file log, failed posts (e.g.
        # E2EE key-claim errors, store-lock contention) vanish silently and
        # answers are missing in the room with no trace. Log to hook.log too.
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            _fh = logging.FileHandler(data_dir / "hook.log")
            _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logging.getLogger().addHandler(_fh)
        except Exception as exc:
            sys.stderr.write(f"hook file logging unavailable: {exc}\n")
    if args.mode == "relay":
        relay_mode(data_dir, args.arg1 or "status", args.arg2)
        return
    cfg = Config(data_dir)
    if args.mode == "cleanup":
        # One-shot device hygiene (weekly systemd timer; the bot's sync loop
        # runs the same check every MATRIX_CLEANUP_EVERY_POLLS polls).
        # main() is already async — call the blocking helper directly.
        n = _cleanup_devices(cfg, dry_run=(args.arg1 == "dry-run"))
        sys.exit(0 if n >= 0 else 1)
    if args.mode == "bot":
        await bot_mode(cfg)
    else:
        await hook_mode(cfg)


if __name__ == "__main__":
    asyncio.run(main())
